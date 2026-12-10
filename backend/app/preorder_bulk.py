"""Pause existing Kaspi preorders and restore them through the local agent."""

import re
from hashlib import sha256
from xml.etree import ElementTree

from fastapi import HTTPException
from sqlalchemy import select

from .dumping_models import DumpingPolicy
from .fast_dumping_models import FastDumpingPolicy
from .models import Product
from .product_test_models import ProductTestItem, ProductTestJob
from .workspace_models import Workspace


def run_bulk_action(db, workspace, action, row_keys):
    from .preorder_inventory import read_inventory

    rows = {row["row_key"]: row for row in read_inventory(db, workspace)["items"]}
    db.scalar(select(Workspace.id).where(Workspace.id == workspace).with_for_update())
    queued, skipped = [], []
    for key in dict.fromkeys(row_keys):
        row = rows.get(key)
        try:
            with db.begin_nested():
                if row is None or not row[f"can_bulk_{action}"]:
                    raise HTTPException(409, "Статус товара изменился. Обновите список.")
                if row.get("pending"):
                    raise HTTPException(409, "Kaspi ещё обрабатывает другую операцию по товару.")
                if action == "pause":
                    job = _queue_pause(db, workspace, row)
                else:
                    job = queue_bulk_restore(db, workspace, row["id"])
            queued.append({"row_key": key, "job_id": job["id"]})
        except HTTPException as exc:
            skipped.append({"row_key": key, "name": row["name"] if row else key, "reason": str(exc.detail)})
    db.commit()
    return {"queued": queued, "skipped": skipped}


def _queue_pause(db, workspace, row):
    from .preorder_api import PREFIX
    from .product_test_api import _job_payload, _queue_job

    sku = row["merchant_sku"]
    item = db.scalar(select(ProductTestItem).where(
        ProductTestItem.workspace_id == workspace,
        ProductTestItem.id == row["id"] if row.get("id") else ProductTestItem.merchant_sku == sku,
    ).with_for_update())
    if item is not None and (item.merchant_sku != sku or item.product_id != row.get("product_id")):
        raise HTTPException(409, "Привязка Merchant SKU изменилась.")
    if item is None:
        unresolved = "sku:" + sha256(sku.encode()).hexdigest()[:32]
        item = ProductTestItem(workspace_id=workspace, product_id=row.get("product_id"),
            merchant_sku=sku, input_reference=PREFIX + unresolved, kaspi_product_id=unresolved,
            name=row["name"], kaspi_url="", active=False,
            offers_json={"bulk_pause_pricing": {"input_reference": f"archived-preorder:{sku}"}},
            city_id=row.get("city_id") or "196220100", zone_id=row.get("zone_id") or "Magnum_ZONE1")
        db.add(item)
        db.flush()
    if (item.offers_json or {}).get("mode") == "new_card" and not item.added_at:
        raise HTTPException(409, "Для этого SKU ещё создаётся новая карточка Kaspi.")
    state = (item.offers_json or {}).get("bulk_pause_state")
    if state == "removed" or db.scalar(select(ProductTestJob.id).where(
        ProductTestJob.workspace_id == workspace, ProductTestJob.item_id == item.id,
        ProductTestJob.status.in_(("queued", "leased")),
    ).limit(1)):
        raise HTTPException(409, "По этому SKU уже есть операция снятия или возврата.")
    item.offers_json = {**(item.offers_json or {}), "bulk_pause_state": state or "checking"}
    item.status = "preorder_withdrawing"
    item.last_error = None
    return _job_payload(_queue_job(
        db, workspace_id=workspace, job_type="inspect", reference=f"bulk-pause:{item.id}",
        item_id=item.id, city_id=item.city_id, zone_id=item.zone_id,
        options={"manual_preorder": True, "bulk_preorder_pause": True, "source_sku": sku},
    ))


def _mark_removed(item):
    item.offers_json = {**(item.offers_json or {}), "bulk_pause_state": "removed"}
    item.status = "sale_removed"
    item.active = False
    item.last_error = None


def complete_bulk_pause_inspection(db, *, job, item, result):
    from .dumping_service import _latest_feed_for_update, set_feed_offer_availability
    from .preorder_api import ARCHIVE_AGENT_VERSION, _check_existing
    from .preorder_modes import pause_pricing
    from .product_test_api import _finish_job, _job_payload, _now, _queue_job

    sku = job.options_json["source_sku"]
    catalog = result.get("catalog_state") or {}
    master = str(catalog.get("master_sku") or "")
    if (item is None or not catalog.get("found") or item.merchant_sku != sku
            or catalog.get("sku") != sku or not re.fullmatch(r"\d{5,18}", master)):
        raise ValueError("Kaspi не подтвердил точный Merchant SKU для снятия предзаказа.")
    details = item.offers_json or {}
    unavailable = (catalog.get("row_available") is False or catalog.get("query_mode") == "inactive"
                   or catalog.get("nested_available") in {"no", "false", "0"})
    retrying = details.get("bulk_pause_state") == "withdrawing"
    if unavailable:
        if not retrying or item.kaspi_product_id != master:
            raise ValueError("Офер уже снят с продажи в Kaspi.")
        _mark_removed(item)
        _finish_job(job, {"item_id": item.id})
        db.commit()
        return {"job": _job_payload(job)}
    days, stock, price = (catalog.get(field) for field in ("preorder_days", "stock_count", "price_kzt"))
    if not (type(days) is int and 1 <= days <= 365 and type(stock) is int and 1 <= stock <= 1000000
            and type(price) is int and 1 <= price <= 100000000):
        raise ValueError("Kaspi не подтвердил действующий предзаказ, цену и количество.")

    feed = _latest_feed_for_update(db)
    try:
        product = _check_existing(db, workspace=job.workspace_id, kaspi_id=master,
            merchant_sku=sku, product_id=item.product_id, cabinet_confirmed=True)
    except HTTPException as exc:
        raise ValueError(str(exc.detail)) from exc
    if product is not None and not product.sale_enabled and not retrying:
        raise ValueError("Товар уже отключён в CRM.")

    mirrors = {}
    if feed:
        for field in ("source_xml", "generated_xml"):
            try:
                mirrors[field] = set_feed_offer_availability(
                    getattr(feed, field) or feed.source_xml, sku_candidates={sku}, available=False)
            except ElementTree.ParseError as exc:
                raise ValueError("В XML-зеркале Kaspi ошибка. Снятие не отправлено.") from exc
            except ValueError as exc:
                if str(exc) != "Товар не найден в сохранённом XML по SKU/Kaspi ID":
                    raise
    if product is not None and not retrying:
        saved = {
            "input_reference": (details.get("bulk_pause_pricing") or {}).get("input_reference") or item.input_reference,
            "fast_enabled": _policy_enabled(db, FastDumpingPolicy, product),
            "classic_enabled": _policy_enabled(db, DumpingPolicy, product),
        }
        item.offers_json = {**details, "bulk_pause_pricing": saved}
        pause_pricing(db, product, item, detach_ozon=False)
    if product is not None:
        product.sale_enabled = False
        product.sale_state_overridden = True
        item.product_id = product.id
    for field, value in mirrors.items():
        setattr(feed, field, value)
    if mirrors:
        feed.generated_at = _now()
    item.kaspi_product_id = master
    item.preorder_days, item.stock_count, item.test_price_kzt = days, stock, price
    item.offers_json = {**(item.offers_json or {}), "bulk_pause_state": "withdrawing", "existing_merchant_sku": sku}
    item.active = False
    followup = _queue_job(
        db, workspace_id=job.workspace_id, job_type="withdraw_preorder", reference=sku,
        item_id=item.id, city_id=item.city_id, zone_id=item.zone_id,
        options={"manual_preorder": True, "bulk_preorder_pause": True, "minimum_agent_version": ARCHIVE_AGENT_VERSION,
                 "merchant_sku": sku, "master_sku": master},
    )
    _finish_job(job, {"item_id": item.id, "withdraw_job_id": followup.id})
    db.commit()
    return {"job": _job_payload(job)}


def queue_bulk_restore(db, workspace, item_id):
    from .preorder_api import PreorderRequest, _connect_preorder

    item = db.scalar(select(ProductTestItem).where(
        ProductTestItem.workspace_id == workspace, ProductTestItem.id == item_id,
    ).with_for_update())
    if item is None or (item.offers_json or {}).get("bulk_pause_state") != "removed":
        raise HTTPException(409, "Kaspi ещё не подтвердил снятие этого предзаказа.")
    product = db.get(Product, item.product_id) if item.product_id else None
    if product is not None and product.sale_enabled:
        raise HTTPException(409, "Товар уже в продаже.")
    return _connect_preorder(PreorderRequest(
        reference=item.merchant_sku, price_kzt=int(item.test_price_kzt), preorder_days=item.preorder_days,
        stock_count=item.stock_count, city_id=item.city_id, zone_id=item.zone_id,
    ), db, item_id=item.id, restore_bulk=True)["job"]


def _policy_enabled(db, model, product):
    return bool(db.scalar(select(model.enabled).where(
        model.workspace_id == product.workspace_id, model.product_id == product.id)))


def restore_bulk_pricing(db, product, item):
    from .fast_dumping_service import ensure_state, utcnow

    saved = (item.offers_json or {}).get("bulk_pause_pricing") or {}
    item.input_reference = saved.get("input_reference") or item.input_reference
    for model, flag in ((DumpingPolicy, "classic_enabled"), (FastDumpingPolicy, "fast_enabled")):
        if not saved.get(flag):
            continue
        policy = db.scalar(select(model).where(model.workspace_id == product.workspace_id,
            model.product_id == product.id).with_for_update())
        if policy is not None:
            policy.enabled = True
            if model is FastDumpingPolicy:
                state = ensure_state(db, policy=policy, workspace_id=product.workspace_id)
                state.next_scan_at = utcnow()
