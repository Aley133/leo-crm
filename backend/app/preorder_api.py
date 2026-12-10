"""Explicit Kaspi preorder connection through existing Product Test agent jobs."""

import re
from hashlib import sha256
from decimal import Decimal
from urllib.parse import urlsplit
from typing import Annotated, Literal
from xml.etree import ElementTree

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select, or_, and_, update, func
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError

from .auth import require_service_token
from .db import get_db
from .models import Product, ProductStatus
from .product_test_models import ProductTestItem, ProductTestJob
from .fast_dumping_models import FastDumpingJob
from .dumping_models import DumpingRun, KaspiXmlFeed
from .workspace_context import current_workspace_id
from .workspace_models import Workspace

router = APIRouter(
    prefix="/api/preorder",
    tags=["preorder"],
    dependencies=[Depends(require_service_token)],
)
PREFIX = "manual-preorder:"
ARCHIVE_AGENT_VERSION = "1.1.28"


def _confirmed_legacy_alias_ids(db, products, *, kaspi_id, merchant_sku, cabinet_confirmed):
    """Only explicitly shared stock plus exact cabinet proof can identify aliases.

    A shared physical product alone does not make different Kaspi cards the
    same offer. The tolerated alias is specifically the old XML SKU-as-master.
    """
    if not cabinet_confirmed or not merchant_sku or kaspi_id.startswith("sku:"):
        return set()
    canonical = [p for p in products if p.kaspi_product_id == kaspi_id
                 or str(p.kaspi_product_id or "").startswith(kaspi_id + "_")]
    if len(canonical) != 1:
        return set()
    from .product_inventory_group import inventory_owner_ids_for_products
    owners = inventory_owner_ids_for_products(db, {p.id for p in products})
    owner = owners[canonical[0].id]
    return {p.id for p in products if p.kaspi_product_id == merchant_sku
            and owners.get(p.id) == owner and p.id != canonical[0].id}


def supports_archive_preorder(version: str | None) -> bool:
    return bool(version and re.fullmatch(r"\d+\.\d+\.\d+", version)
                and tuple(map(int, version.split("."))) >= (1, 1, 25))


class PreorderPricing(BaseModel):
    dump_enabled: bool = False
    ozon_url: str | None = Field(default=None, max_length=2000)
    rocket_enabled: bool = False
    minimum_profit_kzt: int = Field(default=1000, ge=0, le=100000000)

    @model_validator(mode="after")
    def validate_pricing(self):
        if self.rocket_enabled and not self.dump_enabled:
            raise ValueError("Включите демпинг перед полной автоматизацией")
        if self.dump_enabled:
            from .supplier_identity import parse_supplier_url
            parts = urlsplit(self.ozon_url or "")
            if (parts.scheme != "https" or parts.username or parts.password
                    or parse_supplier_url(self.ozon_url or "").supplier_code != "ozon"):
                raise ValueError("Для демпинга укажите ссылку https на товар Ozon")
        return self


class PreorderRequest(PreorderPricing):
    reference: str = Field(min_length=1, max_length=2000)
    price_kzt: int = Field(gt=0, le=100000000)
    preorder_days: int = Field(ge=1, le=365)
    stock_count: int = Field(default=5, ge=1, le=1000000)
    city_id: str = Field(default="196220100", min_length=1, max_length=32)
    zone_id: str = Field(default="Magnum_ZONE1", min_length=1, max_length=64)


class PreorderEdit(PreorderPricing):
    price_kzt: int = Field(gt=0, le=100000000)
    preorder_days: int = Field(ge=1, le=365)
    stock_count: int | None = Field(default=None, ge=1, le=1000000)


def resolve_reference(db: Session, *, workspace: int, reference: str) -> tuple[str, str]:
    reference = reference.strip()
    if "://" in reference or "/" in reference:
        return card_id(reference), reference
    if not reference or len(reference) > 128:
        raise HTTPException(422, "Укажите SKU или ссылку на карточку Kaspi")
    # Merchant SKU is not necessarily a master ID. Exact local mappings take
    # precedence over numeric prefixes, and never cross workspace boundaries.
    ids = set(db.scalars(select(Product.kaspi_product_id).where(
        Product.workspace_id == workspace, Product.merchant_sku == reference
    )).all())
    ids.update(db.scalars(select(ProductTestItem.kaspi_product_id).where(
        ProductTestItem.workspace_id == workspace,
        ProductTestItem.merchant_sku == reference,
    )).all())
    ids = {re.sub(r"^(\d{5,18})_[^\s/]+$", r"\1", str(value)) for value in ids if value}
    if len(ids) > 1:
        # Old Test/import rows can contain the merchant SKU instead of a
        # master ID. Resolve the exact offer read-only in the cabinet rather
        # than rejecting it or picking an arbitrary historical mapping.
        return "sku:" + sha256(reference.encode()).hexdigest()[:32], reference
    master = next(iter(ids), None)
    # Older XML imports stored the entire merchant SKU in kaspi_product_id.
    # Keep its product/history, but resolve the actual master in the cabinet.
    match = re.fullmatch(r"(\d{5,18})(?:_[^\s/]{1,109})?", str(master or reference))
    master = match.group(1) if match else None
    if not master:
        return "sku:" + sha256(reference.encode()).hexdigest()[:32], reference
    # Prefer a previously confirmed URL to avoid rediscovering an old card.
    urls = db.scalars(select(ProductTestItem.kaspi_url).where(
        ProductTestItem.workspace_id == workspace,
        ProductTestItem.kaspi_product_id == master,
    )).all()
    for url in urls:
        if not url:
            continue
        try:
            if card_id(url) == master:
                return master, url
        except HTTPException:
            continue
    # The existing agent resolves a master ID to the real public card URL.
    return master, master


def card_id(reference: str) -> str:
    try:
        parts = urlsplit(reference.strip())
        port = parts.port
    except ValueError as exc:
        raise HTTPException(422, "Некорректная ссылка Kaspi") from exc
    match = re.fullmatch(r"/shop/p/[^/]+-(\d{5,18})/?", parts.path)
    if (
        parts.scheme != "https"
        or parts.hostname != "kaspi.kz"
        or port not in (None, 443)
        or parts.username
        or parts.password
        or not match
    ):
        raise HTTPException(
            422, "Вставьте полную ссылку https://kaspi.kz/shop/p/… на карточку товара"
        )
    return match.group(1)


def assert_no_preorder_write(db: Session, *, product: Product, classic: bool = False) -> None:
    from .preorder_modes import pricing_locked, preorder_item
    item = preorder_item(db, product) if classic else None
    if item is not None and not (item.offers_json or {}).get("stock_mode"):
        raise HTTPException(409, "Предзаказ использует только мониторинг Ozon и Fast Dumping. Измените режим в предзаказе.")
    if pricing_locked(db, product):
        raise HTTPException(409, "Управление ценой заблокировано предзаказом. Включите «Демпить этот товар» в предзаказе.")
    pending = db.scalar(
        select(ProductTestJob.id)
        .join(ProductTestItem, ProductTestItem.id == ProductTestJob.item_id)
        .where(
            ProductTestJob.workspace_id == product.workspace_id,
            ProductTestItem.workspace_id == product.workspace_id,
            ProductTestItem.input_reference.startswith(PREFIX),
            or_(ProductTestItem.product_id == product.id,
                ProductTestItem.kaspi_product_id == product.kaspi_product_id),
            ProductTestJob.status.in_(("queued", "leased")),
        )
        .limit(1)
    )
    if pending:
        raise HTTPException(
            409, "Дождитесь подключения предзаказа к Kaspi перед изменением демпинга"
        )


def _check_existing(db: Session, *, workspace: int, kaspi_id: str,
                    merchant_sku: str | None = None, product_id: int | None = None,
                    allow_unresolved: bool = False,
                    cabinet_confirmed: bool = False) -> Product | None:
    from .dumping_service import physical_stock_counts
    from .product_inventory_group import inventory_owner_ids_for_products

    products = db.scalars(
        select(Product)
        .where(Product.workspace_id == workspace, or_(
            Product.kaspi_product_id == kaspi_id,
            Product.kaspi_product_id.startswith(kaspi_id + "_", autoescape=True),
            Product.merchant_sku == merchant_sku if merchant_sku else False,
        ))
        .with_for_update()
    ).all()
    # A master card can have several merchant offers/history rows. Select the
    # exact offer first; never treat all rows of a master as interchangeable.
    exact = [p for p in products if merchant_sku and p.merchant_sku == merchant_sku]
    alias_ids = _confirmed_legacy_alias_ids(db, exact, kaspi_id=kaspi_id,
        merchant_sku=merchant_sku, cabinet_confirmed=cabinet_confirmed)
    if exact:
        products = [p for p in exact if p.id not in alias_ids]
    if product_id is not None:
        linked = [p for p in products if p.id == product_id]
        if not linked:
            raise HTTPException(409, "Привязка предзаказа не совпадает с выбранным офером Kaspi")
        products = linked
    if len(products) > 1:
        if allow_unresolved and product_id is None:
            # Inspection will supply the actual merchant SKU before any write.
            return None
        if exact:
            raise HTTPException(409,
                f"В CRM несколько товаров с Merchant SKU {merchant_sku}: "
                + ", ".join(f"ID {p.id} / Kaspi {p.kaspi_product_id}" for p in products)
                + ". Нужна сверка привязок товаров; запись в Kaspi не отправлена.")
        raise HTTPException(
            409, "Не удалось однозначно выбрать офер. Укажите его точный Merchant SKU"
        )
    if not products:
        return None
    product = products[0]
    if merchant_sku and product.merchant_sku == merchant_sku and not (
        product.kaspi_product_id == kaspi_id
        or str(product.kaspi_product_id or "").startswith(kaspi_id + "_")
        or kaspi_id.startswith("sku:")
        or (cabinet_confirmed and product.kaspi_product_id == merchant_sku)
    ):
        raise HTTPException(409, "Merchant SKU связан с другой карточкой Kaspi")
    if not kaspi_id.startswith("sku:"):
        conflicting = [p for p in exact if p.id != product.id and p.id not in alias_ids
            and p.kaspi_product_id != kaspi_id
            and not str(p.kaspi_product_id or "").startswith(kaspi_id + "_")]
        if conflicting:
            raise HTTPException(409,
                f"Merchant SKU {merchant_sku} занят другой записью товара CRM: "
                + ", ".join(f"ID {p.id} / Kaspi {p.kaspi_product_id}" for p in conflicting)
                + ". Нужна сверка привязок; запись в Kaspi не отправлена.")
    guarded_ids = {product.id} | alias_ids
    owners = inventory_owner_ids_for_products(db, guarded_ids)
    if (
        physical_stock_counts(
            db, product_ids={product.id}, owner_by_product=owners
        ).get(product.id, 0)
        > 0
    ):
        raise HTTPException(
            409, "У товара есть физический остаток. Его нельзя заменять предзаказом"
        )
    pending = db.scalar(
        select(FastDumpingJob.id)
        .where(
            FastDumpingJob.workspace_id == workspace,
            FastDumpingJob.product_id.in_(guarded_ids),
            FastDumpingJob.status.in_(
                ("queued_apply", "leased_apply", "queued_verify", "leased_verify")
            ),
        )
        .limit(1)
    )
    legacy_pending = db.scalar(
        select(DumpingRun.id)
        .where(
            DumpingRun.workspace_id == workspace,
            DumpingRun.product_id.in_(guarded_ids),
            DumpingRun.status.in_(("queued_local", "leased_local")),
        )
        .limit(1)
    )
    # Read-only serialization guard: enabled pricing settings are not a
    # preorder prerequisite, but an outstanding write must finish first.
    if pending or legacy_pending:
        raise HTTPException(
            409, "Kaspi ещё подтверждает предыдущую запись этой карточки. "
            "Дождитесь её завершения и повторите попытку."
        )
    return product


def _preorder_visibility():
    # Include earlier confirmed Test-product preorders, without exposing public
    # discoveries or incomplete enrollment as managed offers.
    return or_(ProductTestItem.input_reference.startswith(PREFIX), and_(
        ProductTestItem.product_id.is_not(None), ProductTestItem.added_at.is_not(None),
        ProductTestItem.preorder_days > 0))


def _search(statement, model, q):
    if q.strip():
        pattern = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        statement = statement.where(or_(*(column.ilike(pattern, escape="\\") for column in
            (model.name, model.merchant_sku, model.kaspi_product_id))))
    return statement


@router.get("/catalog")
def search_preorder_catalog(q: str = "", limit: int = 30, offset: int = 0,
                           db: Session = Depends(get_db)):
    from .dumping_service import physical_stock_counts
    statement = _search(select(Product).where(Product.workspace_id == current_workspace_id()), Product, q)
    total = db.scalar(select(func.count()).select_from(statement.subquery()))
    products = db.scalars(statement.order_by(Product.id.desc()).offset(max(0, offset)).limit(min(100, max(1, limit)))).all()
    counts = physical_stock_counts(db, product_ids={p.id for p in products})
    return {"total": total, "items": [{"product_id": p.id, "name": p.name,
        "merchant_sku": p.merchant_sku, "kaspi_product_id": p.kaspi_product_id,
        "sale_enabled": p.sale_enabled, "physical_stock": counts.get(p.id, 0)} for p in products]}


@router.get("")
def read_preorders(db: Session = Depends(get_db), q: str = "", limit: int = 100, offset: int = 0):
    from .product_test_api import _item_payload, _product_test_agent_status
    from .dumping_service import physical_stock_counts
    workspace = current_workspace_id()
    statement = _search(select(ProductTestItem).where(
        ProductTestItem.workspace_id == workspace,
        _preorder_visibility()), ProductTestItem, q)
    total = db.scalar(select(func.count()).select_from(statement.subquery()))
    items = db.scalars(statement.order_by(ProductTestItem.updated_at.desc(), ProductTestItem.id.desc())
        .offset(max(0, offset)).limit(min(200, max(1, limit)))).all()
    return {"items": _preorder_rows(db, items, workspace), "total": total,
            "agent": _product_test_agent_status(workspace), "required_agent_version": ARCHIVE_AGENT_VERSION}


def _preorder_rows(db, items, workspace, *, products=None, counts=None):
    from .product_test_api import _item_payload
    from .dumping_service import physical_stock_counts
    ids = {i.product_id for i in items if i.product_id}
    if products is None:
        products = {p.id: p for p in db.scalars(select(Product).where(
            Product.workspace_id == workspace, Product.id.in_(ids))).all()}
    if counts is None:
        counts = physical_stock_counts(db, product_ids=ids)
    operations = db.execute(select(ProductTestJob.id, ProductTestJob.item_id, ProductTestJob.status,
        ProductTestJob.job_type, ProductTestJob.created_at, ProductTestJob.lease_until).where(
        ProductTestJob.workspace_id == workspace, ProductTestJob.item_id.in_([i.id for i in items]),
        ProductTestJob.status.in_(("queued", "leased"))).order_by(ProductTestJob.id)).mappings().all()
    pending = {}
    for operation in operations:
        pending.setdefault(operation["item_id"], dict(operation))
    rows = []
    for item in items:
        stock = counts.get(item.product_id, 0)
        product = products.get(item.product_id)
        status = item.status
        if item.id not in pending:
            if status in {"preorder_disabled", "error", "preorder_withdrawing"}:
                pass
            elif product and not product.sale_enabled:
                status = "sale_removed"
            elif stock > 0:
                status = "stock_trading"
            elif (item.offers_json or {}).get("stock_mode"):
                status = "ready_to_resume"
        rows.append({**_item_payload(item), "physical_stock": stock, "status": status,
            "pending": item.id in pending, "operation": pending.get(item.id),
            "can_connect": stock <= 0 and item.id not in pending})
    return rows


@router.get("/offers")
def list_all_preorder_offers(db: Session = Depends(get_db), request: Request = None, fresh: bool = False):
    from .preorder_inventory import read_inventory
    from .product_test_api import _product_test_agent_status
    workspace = current_workspace_id()
    def build():
        from sqlalchemy import text
        from .fast_dumping_diagnostics import trace_fast_operation
        with trace_fast_operation("preorder_inventory", workspace) as trace:
            try:
                if db.bind.dialect.name == "postgresql":
                    db.execute(text("SELECT set_config('statement_timeout', '10000', true), set_config('lock_timeout', '1000', true)"))
                snapshot = read_inventory(db, workspace)
                db.commit()
                trace.outcome = "completed"
                return snapshot
            except SQLAlchemyError:
                db.rollback()
                raise HTTPException(503, "База не завершила обновление списка. Повторите через несколько секунд.",
                    headers={"Retry-After": "3"})
            except BaseException:
                db.rollback()
                raise
    if request is None:  # Direct service callers do not share HTTP snapshots.
        result = build()
    else:
        from .preorder_snapshot_cache import inventory_snapshot
        result = inventory_snapshot(db, workspace, build, fresh=fresh)
    return {**result, "agent": _product_test_agent_status(workspace),
        "required_agent_version": ARCHIVE_AGENT_VERSION}


class PreorderAction(BaseModel):
    action: Literal["disable", "withdraw", "restore"]


class BulkPreorderAction(BaseModel):
    action: Literal["pause", "restore"]
    workspace_id: int = Field(ge=1)
    row_keys: list[Annotated[str, Field(min_length=1, max_length=140)]] = Field(min_length=1, max_length=25)


@router.post("/bulk-actions")
def manage_preorders_bulk(payload: BulkPreorderAction, db: Session = Depends(get_db)):
    from .preorder_bulk import run_bulk_action

    workspace = current_workspace_id()
    if payload.workspace_id != workspace:
        raise HTTPException(409, "Активный магазин изменился. Откройте нужный магазин и повторите.")
    return run_bulk_action(db, workspace, payload.action, payload.row_keys)


@router.post("/{item_id}/actions")
def manage_preorder(item_id: int, payload: PreorderAction, db: Session = Depends(get_db)):
    from .product_test_api import _queue_job, _job_payload, _item_payload
    from .preorder_modes import pause_pricing
    workspace = current_workspace_id()
    db.scalar(select(Workspace).where(Workspace.id == workspace).with_for_update())
    item = db.scalar(select(ProductTestItem).where(ProductTestItem.workspace_id == workspace,
        ProductTestItem.id == item_id, _preorder_visibility()).with_for_update())
    if item is None:
        raise HTTPException(404, "Предзаказ не найден в текущем магазине")
    if payload.action == "restore":
        from .preorder_bulk import queue_bulk_restore

        job = queue_bulk_restore(db, workspace, item.id)
        db.commit()
        return {"item": _item_payload(item), "job": job}
    if db.scalar(select(ProductTestJob.id).where(ProductTestJob.workspace_id == workspace,
        ProductTestJob.item_id == item_id, ProductTestJob.status.in_(("queued", "leased"))).limit(1)):
        raise HTTPException(409, "Дождитесь завершения текущей операции Kaspi")
    product = db.scalar(select(Product).where(Product.workspace_id == workspace,
        Product.id == item.product_id).with_for_update()) if item.product_id else None
    if product:
        # Block competing writes before pausing, including aliases and verification.
        _check_existing_writes(db, workspace, product.id)
        original = dict(item.offers_json or {})
        item.offers_json = {**original, "dump_enabled": False}
        pause_pricing(db, product, item)
        item.offers_json = {**item.offers_json, "dump_enabled": original.get("dump_enabled", False)}
    item.active = False
    item.last_error = None
    if payload.action == "disable":
        item.offers_json = {**(item.offers_json or {}), "management_disabled": True}
        item.status = "preorder_disabled"
        db.commit()
        return {"item": _item_payload(item)}
    if not product or item.merchant_sku.startswith(PREFIX):
        raise HTTPException(409, "Сначала подтвердите привязку товара к Kaspi")
    product.sale_enabled = False
    product.sale_state_overridden = True
    item.status = "preorder_withdrawing"
    job = _queue_job(db, workspace_id=workspace, job_type="withdraw_preorder", reference=item.merchant_sku,
        item_id=item.id, city_id=item.city_id, zone_id=item.zone_id,
        options={"manual_preorder": True, "minimum_agent_version": "1.1.28",
            "merchant_sku": item.merchant_sku, "master_sku": item.kaspi_product_id})
    db.commit()
    return {"item": _item_payload(item), "job": _job_payload(job)}


def _check_existing_writes(db, workspace, product_id):
    from .preorder_modes import _offer_products
    product = db.get(Product, product_id)
    ids = {p.id for p in _offer_products(db, product)}
    if (db.scalar(select(FastDumpingJob.id).where(FastDumpingJob.workspace_id == workspace,
            FastDumpingJob.product_id.in_(ids), FastDumpingJob.status.in_(
                ("queued_apply", "leased_apply", "queued_verify", "leased_verify"))).limit(1))
        or db.scalar(select(DumpingRun.id).where(DumpingRun.workspace_id == workspace,
            DumpingRun.product_id.in_(ids), DumpingRun.status.in_(("queued_local", "leased_local"))).limit(1))):
        raise HTTPException(409, "Kaspi ещё подтверждает предыдущую запись. Повторите после её завершения.")


def complete_preorder_withdrawal(db, *, job, result):
    from .product_test_api import _finish_job, _job_payload
    state = result.get("after") or {}
    if (not state.get("found") or state.get("sku") != job.options_json["merchant_sku"]
            or str(state.get("master_sku")) != job.options_json["master_sku"]
            or not (state.get("row_available") is False or state.get("nested_available") in ("no", "false", "0")
                    or state.get("query_mode") == "inactive")):
        raise ValueError("Kaspi не подтвердил снятие точного SKU с продажи")
    item = db.scalar(select(ProductTestItem).where(ProductTestItem.id == job.item_id,
        ProductTestItem.workspace_id == job.workspace_id).with_for_update())
    if job.options_json.get("bulk_preorder_pause"):
        from .preorder_bulk import _mark_removed
        _mark_removed(item)
    else:
        item.status = "sale_removed"
        item.active = False
        item.last_error = None
    _finish_job(job, result)
    db.commit()
    return {"job": _job_payload(job)}


@router.post("")
def connect_preorder(payload: PreorderRequest, db: Session = Depends(get_db)):
    return _connect_preorder(payload, db)


def _connect_preorder(payload: PreorderRequest, db: Session, *, item_id: int | None = None, restore_bulk: bool = False):
    from .product_test_api import _queue_job, _item_payload, _job_payload

    workspace = current_workspace_id()
    db.scalar(select(Workspace).where(Workspace.id == workspace).with_for_update())
    kaspi_id, inspection_reference = resolve_reference(
        db, workspace=workspace, reference=payload.reference
    )
    source_sku = payload.reference.strip() if "://" not in payload.reference else None
    items = db.scalars(
        select(ProductTestItem)
        .where(
            ProductTestItem.workspace_id == workspace,
            ProductTestItem.id == item_id if item_id is not None else or_(
                ProductTestItem.kaspi_product_id == kaspi_id,
                ProductTestItem.merchant_sku == source_sku if source_sku else False),
        )
        .with_for_update()
    ).all()
    exact_items = [i for i in items if source_sku and i.merchant_sku == source_sku]
    if exact_items:
        items = exact_items
    if len(items) > 1:
        raise HTTPException(409, "Укажите точный Merchant SKU нужного офера")
    if item_id is not None and not items:
        raise HTTPException(404, "Предзаказ не найден в текущем магазине")
    item = items[0] if items else None
    existing_sku = (item.offers_json or {}).get("existing_merchant_sku") if item else None
    if not existing_sku and item and not item.merchant_sku.startswith(PREFIX):
        existing_sku = item.merchant_sku
    # Public Product Test discoveries use the master ID as a temporary SKU.
    # It is not proof that an offer exists in this merchant's cabinet. Older
    # attempts also copied this placeholder into existing_merchant_sku.
    if (item and not item.product_id and not item.added_at
            and existing_sku == item.kaspi_product_id):
        existing_sku = None
        item.offers_json = {key: value for key, value in (item.offers_json or {}).items()
                            if key != "existing_merchant_sku"}
    product = _check_existing(
        db, workspace=workspace, kaspi_id=kaspi_id,
        merchant_sku=existing_sku or source_sku,
        product_id=item.product_id if item else None, allow_unresolved=True,
    )
    inspection_sku = existing_sku or (product.merchant_sku if product else None) or source_sku
    from .preorder_modes import pause_pricing
    if item is not None:
        pending = db.scalar(
            select(ProductTestJob.id)
            .where(
                ProductTestJob.workspace_id == workspace,
                ProductTestJob.item_id == item.id,
                ProductTestJob.status.in_(("queued", "leased")),
            )
            .limit(1)
        )
        if pending:
            raise HTTPException(
                409, "Эта карточка уже подключается. Дождитесь результата"
            )
    else:
        item = ProductTestItem(
            workspace_id=workspace,
            input_reference=PREFIX + kaspi_id,
            kaspi_product_id=kaspi_id,
            merchant_sku=PREFIX + kaspi_id,
            name="Карточка Kaspi " + kaspi_id,
            kaspi_url=payload.reference.strip(),
        )
        db.add(item)
        db.flush()
    item.kaspi_product_id = kaspi_id
    item.input_reference = PREFIX + kaspi_id
    item.kaspi_url = inspection_reference
    item.city_id = payload.city_id.strip()
    item.zone_id = payload.zone_id.strip()
    item.test_price_kzt = Decimal(payload.price_kzt)
    item.preorder_days = payload.preorder_days
    item.stock_count = payload.stock_count
    item.product_id = product.id if product else None
    item.status = "preorder_inspecting"
    item.active = False
    item.last_error = None
    item.offers_json = {**(item.offers_json or {}), "source_sku": inspection_sku, "stock_mode": False}
    if not restore_bulk:
        item.offers_json = {**item.offers_json, "mode": "manual_preorder", "manual_preorder": True,
                            "dump_enabled": payload.dump_enabled, "ozon_url": payload.ozon_url,
                            "rocket_enabled": payload.rocket_enabled,
                            "minimum_profit_kzt": payload.minimum_profit_kzt, "management_disabled": False}
    if existing_sku:
        item.offers_json = {**item.offers_json, "existing_merchant_sku": existing_sku}
    if product and not restore_bulk:
        pause_pricing(db, product, item)
    job = _queue_job(
        db,
        workspace_id=workspace,
        job_type="inspect",
        reference=item.kaspi_url,
        item_id=item.id,
        city_id=item.city_id,
        zone_id=item.zone_id,
        options={"manual_preorder": True, "preorder_archive": True, "restore_bulk": restore_bulk,
                 "master_sku": None if kaspi_id.startswith("sku:") else kaspi_id,
                 "source_sku": inspection_sku, "product_name": product.name if product else None},
    )
    if not restore_bulk:
        db.commit()
    return {"item": _item_payload(item), "job": _job_payload(job)}


@router.patch("/{item_id}")
def edit_preorder(
    item_id: int, payload: PreorderEdit, db: Session = Depends(get_db)
):
    item = db.scalar(
        select(ProductTestItem).where(
            ProductTestItem.id == item_id,
            ProductTestItem.workspace_id == current_workspace_id(),
            _preorder_visibility(),
        )
    )
    if item is None:
        raise HTTPException(404, "Предзаказ не найден в текущем магазине")
    # Serialize by workspace and preserve the selected item throughout the
    # existing offer confirmation pipeline. XML waits for Kaspi confirmation.
    return _connect_preorder(
        PreorderRequest(
            reference=(item.offers_json or {}).get("source_sku")
                or (item.merchant_sku if not item.merchant_sku.startswith(PREFIX) else None)
                or item.kaspi_url,
            price_kzt=payload.price_kzt,
            preorder_days=payload.preorder_days,
            stock_count=payload.stock_count if payload.stock_count is not None else item.stock_count,
            city_id=item.city_id,
            zone_id=item.zone_id,
            **payload.model_dump(include={"dump_enabled", "ozon_url", "rocket_enabled", "minimum_profit_kzt"}),
        ),
        db,
        item_id=item_id,
    )


def persist_preorder_inspection(db: Session, *, job: ProductTestJob, result: dict):
    from .product_test_api import _queue_job, _finish_job, _item_payload, _job_payload
    from .product_images import normalize_product_image_url

    db.scalar(
        select(Workspace).where(Workspace.id == job.workspace_id).with_for_update()
    )
    item = db.scalar(
        select(ProductTestItem)
        .where(
            ProductTestItem.id == job.item_id,
            ProductTestItem.workspace_id == job.workspace_id,
        )
        .with_for_update()
    )
    if job.options_json.get("bulk_preorder_pause"):
        from .preorder_bulk import complete_bulk_pause_inspection
        return complete_bulk_pause_inspection(db, job=job, item=item, result=result)
    master = str(result.get("kaspi_product_id") or "")
    unresolved = item is not None and item.kaspi_product_id != master
    catalog = result.get("catalog_state") or {}
    source_sku = (job.options_json or {}).get("source_sku")
    if job.options_json.get("restore_bulk") and (not catalog.get("found") or catalog.get("sku") != source_sku):
        raise ValueError("Kaspi не подтвердил точный Merchant SKU для возврата предзаказа")
    cabinet_proof = (catalog.get("found") and str(catalog.get("master_sku")) == master
                     and source_sku and source_sku in (catalog.get("sku"), catalog.get("master_sku")))
    if (item is None or not re.fullmatch(r"\d{5,18}", master)
        or not result.get("product_name") or (unresolved and not cabinet_proof)):
        raise ValueError("Agent не подтвердил выбранную карточку Kaspi")
    if catalog.get("found") and (
        str(catalog.get("master_sku")) != master
        or (source_sku and source_sku != master and catalog.get("sku") != source_sku)
    ):
        raise ValueError("Agent не подтвердил точный офер выбранного предзаказа")
    exact_cabinet_proof = bool(catalog.get("found")
        and str(catalog.get("master_sku")) == master
        and source_sku == catalog.get("sku"))
    try:
        product = _check_existing(db, workspace=job.workspace_id, kaspi_id=master,
                                  merchant_sku=catalog.get("sku"), product_id=item.product_id,
                                  cabinet_confirmed=exact_cabinet_proof)
    except HTTPException as exc:
        raise ValueError(exc.detail) from exc
    # A legacy Test item may still store the merchant SKU as its master ID.
    # Reuse it after cabinet confirmation even when the new manual item already
    # has the correct master. Otherwise enrollment hits the unique SKU guard.
    if unresolved or (catalog.get("found") and catalog.get("sku")):
        existing = db.scalars(select(ProductTestItem).where(
            ProductTestItem.workspace_id == job.workspace_id,
            ProductTestItem.id != item.id,
            or_(ProductTestItem.kaspi_product_id == master if unresolved else False,
                ProductTestItem.merchant_sku == catalog["sku"]),
        ).with_for_update()).all()
        exact_items = [i for i in existing if i.merchant_sku == catalog["sku"]]
        if exact_items:
            existing = exact_items
        else:
            # A different real offer of this master is not a duplicate.
            existing = [i for i in existing if i.merchant_sku.startswith(PREFIX)
                        or (not i.product_id and not i.added_at
                            and i.merchant_sku == i.kaspi_product_id)]
        if len(existing) > 1:
            raise ValueError("В CRM несколько записей выбранной карточки")
        if existing:
            target = existing[0]
            if (target.product_id is not None
                    and (product is None or target.product_id != product.id)):
                raise ValueError("Merchant SKU связан с другим товаром CRM")
            if (target.kaspi_product_id != master
                    and not (product and target.product_id == product.id)):
                raise ValueError("Merchant SKU связан с другой карточкой Kaspi")
            if db.scalar(select(ProductTestJob.id).where(
                ProductTestJob.workspace_id == job.workspace_id,
                ProductTestJob.item_id == target.id,
                ProductTestJob.status.in_(("queued", "leased")),
            ).limit(1)):
                raise ValueError("Эта карточка уже подключается. Дождитесь результата")
            # Keep the real SKU row when retrying alongside a failed temporary
            # preorder; move all jobs, including the current one, to its ID.
            winner, loser = (item, target) if item.merchant_sku == catalog["sku"] else (target, item)
            for field in ("test_price_kzt", "preorder_days", "stock_count", "city_id", "zone_id"):
                setattr(winner, field, getattr(item, field))
            winner.offers_json = {**(target.offers_json or {}), **item.offers_json}
            db.execute(update(ProductTestJob).where(
                ProductTestJob.workspace_id == job.workspace_id, ProductTestJob.item_id == loser.id
            ).values(item_id=winner.id))
            db.delete(loser)
            db.flush()
            item = winner
    item.kaspi_product_id = master
    item.input_reference = PREFIX + master
    item.active = False
    item.product_id = product.id if product else None
    if catalog.get("found"):
        item.offers_json = {**item.offers_json, "existing_merchant_sku": catalog["sku"]}
    item.name = str(result["product_name"])[:500]
    product_url = str(result.get("product_url") or "")
    if product_url:
        try:
            if card_id(product_url) == item.kaspi_product_id:
                item.kaspi_url = product_url
        except HTTPException:
            pass
    item.brand = str(result.get("brand") or item.brand or "")[:255] or None
    item.image_url = normalize_product_image_url(result.get("image_url")) or item.image_url
    if product and not job.options_json.get("restore_bulk"):
        from .preorder_modes import pause_pricing
        pause_pricing(db, product, item)
    item.status = "adding_to_kaspi"
    followup = _queue_job(
        db,
        workspace_id=job.workspace_id,
        job_type="create_offer",
        reference=f"item:{item.id}",
        item_id=item.id,
        city_id=item.city_id,
        zone_id=item.zone_id,
        options={
            "manual_preorder": True,
            "restore_bulk": bool(job.options_json.get("restore_bulk")),
            "preorder_archive": bool((job.options_json or {}).get("preorder_archive")),
            "master_sku": item.kaspi_product_id,
            "merchant_sku": (item.offers_json or {}).get("existing_merchant_sku"),
            "cabinet_sku_confirmed": exact_cabinet_proof,
            "model": item.name,
            "initial_price_kzt": int(item.test_price_kzt),
            "stock_count": item.stock_count,
            "preorder_days": item.preorder_days,
        },
    )
    _finish_job(job, {"item_id": item.id, "create_job_id": followup.id})
    db.commit()
    return {"job": _job_payload(job), "item": _item_payload(item)}


def enroll_preorder(db: Session, *, job: ProductTestJob, result: dict):
    from .product_test_api import (
        _finish_job,
        _item_payload,
        _job_payload,
        _now,
        build_product_test_xml,
    )

    db.scalar(
        select(Workspace).where(Workspace.id == job.workspace_id).with_for_update()
    )
    feed = db.scalar(
        select(KaspiXmlFeed)
        .where(
            KaspiXmlFeed.workspace_id == job.workspace_id, KaspiXmlFeed.active.is_(True)
        )
        .order_by(KaspiXmlFeed.id.desc())
        .limit(1)
        .with_for_update()
    )
    item = db.scalar(
        select(ProductTestItem)
        .where(
            ProductTestItem.id == job.item_id,
            ProductTestItem.workspace_id == job.workspace_id,
        )
        .with_for_update()
    )
    state = result.get("after") or result.get("before") or {}
    sku = str(result.get("merchant_sku") or state.get("sku") or "").strip()
    if (
        item is None
        or not sku
        or len(sku) > 128
        or ((job.options_json or {}).get("merchant_sku")
            and sku != job.options_json["merchant_sku"])
        or not state.get("found")
        or str(result.get("master_sku") or state.get("master_sku"))
        != item.kaspi_product_id
        or Decimal(str(state.get("price_kzt") or 0)) != item.test_price_kzt
        or int(state.get("preorder_days") or 0) != item.preorder_days
        or int(state.get("stock_count") or 0) != item.stock_count
        or ((job.options_json or {}).get("preorder_archive") and (
            state.get("row_available") is False
            or state.get("nested_available") in ("no", "false", "0")
            or state.get("query_mode") == "inactive"))
    ):
        raise ValueError(
            "Kaspi не подтвердил карточку, цену, остаток и срок предзаказа"
        )
    try:
        product = _check_existing(
            db, workspace=job.workspace_id, kaspi_id=item.kaspi_product_id, merchant_sku=sku,
            product_id=item.product_id,
            cabinet_confirmed=bool((job.options_json or {}).get("cabinet_sku_confirmed")
                and job.options_json.get("merchant_sku") == sku
                and job.options_json.get("master_sku") == item.kaspi_product_id),
        )
    except HTTPException as exc:
        raise ValueError(exc.detail) from exc
    collision_products = db.scalars(
        select(Product)
        .where(
            Product.workspace_id == job.workspace_id,
            Product.merchant_sku == sku,
            Product.kaspi_product_id != item.kaspi_product_id,
            ~Product.kaspi_product_id.startswith(item.kaspi_product_id + "_", autoescape=True),
            Product.id != product.id if product else True,
        )
        .with_for_update()
    ).all()
    alias_ids = _confirmed_legacy_alias_ids(db,
        ([product] if product else []) + collision_products,
        kaspi_id=item.kaspi_product_id, merchant_sku=sku,
        cabinet_confirmed=bool((job.options_json or {}).get("cabinet_sku_confirmed")
            and job.options_json.get("merchant_sku") == sku
            and job.options_json.get("master_sku") == item.kaspi_product_id))
    collision = any(p.id not in alias_ids for p in collision_products)
    item_collision = db.scalar(
        select(ProductTestItem.id)
        .where(
            ProductTestItem.workspace_id == job.workspace_id,
            ProductTestItem.merchant_sku == sku,
            ProductTestItem.id != item.id,
        )
        .limit(1)
    )
    if collision or item_collision:
        raise ValueError("Этот Merchant SKU уже привязан к другой записи CRM")
    # Validate the mirror before touching the CRM product, so a malformed XML
    # cannot leave a half-enrolled product behind in the agent error handler.
    from types import SimpleNamespace

    xml_item = SimpleNamespace(
        active=True,
        test_price_kzt=item.test_price_kzt,
        merchant_sku=sku,
        name=item.name,
        brand=item.brand,
        preorder_days=item.preorder_days,
        stock_count=item.stock_count,
        city_id=item.city_id,
    )
    try:
        mirror = (
            build_product_test_xml(
                feed.generated_xml or feed.source_xml, [xml_item]
            ).decode()
            if feed
            else None
        )
        source_mirror = (
            build_product_test_xml(feed.source_xml, [xml_item]).decode()
            if feed
            else None
        )
    except (ValueError, ElementTree.ParseError) as exc:
        raise ValueError(
            "Не удалось сохранить XML-зеркало предзаказа: " + str(exc)
        ) from exc
    item.merchant_sku = sku
    if product is None:
        product = Product(
            workspace_id=job.workspace_id,
            kaspi_product_id=item.kaspi_product_id,
            merchant_sku=sku,
            name=item.name,
            brand=item.brand,
            image_url=item.image_url,
            status=ProductStatus.ACTIVE.value,
            sale_enabled=True,
        )
        db.add(product)
        db.flush()
    else:
        product.kaspi_product_id = item.kaspi_product_id
        product.merchant_sku = sku
        product.name = item.name
        product.image_url = item.image_url or product.image_url
        product.status = ProductStatus.ACTIVE.value
        product.sale_enabled = True
    product.sale_state_overridden = False
    if mirror:
        feed.generated_xml = mirror
        feed.source_xml = source_mirror
        feed.generated_at = _now()
    item.product_id = product.id
    if job.options_json.get("restore_bulk"):
        from .preorder_bulk import restore_bulk_pricing
        restore_bulk_pricing(db, product, item)
    else:
        from .preorder_modes import activate_preorder_pricing
        activate_preorder_pricing(db, product, item)
    if (item.offers_json or {}).get("bulk_pause_state"):
        item.offers_json = {key: value for key, value in item.offers_json.items()
                            if key not in {"bulk_pause_state", "bulk_pause_pricing"}}
    item.status = "preorder_connected"
    item.added_at = _now()
    item.last_error = None
    _finish_job(
        job, {"product_id": product.id, "merchant_sku": sku}
    )
    db.commit()
    return {
        "job": _job_payload(job),
        "item": _item_payload(item),
        "product_id": product.id,
    }
