from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import dumping_service as classic_dumping
from . import fast_dumping_service as svc
from .dumping_service import (
    SUPPLIER_PREORDER_STOCK_COUNT,
    calculate_safe_floor,
    physical_stock_count,
    resolve_cost_source,
)
from .fast_dumping_models import FastDumpingJob, FastDumpingPolicy, FastDumpingState
from .models import Product
from .fast_dumping_uow import workspace_row


OFFER_VERIFY_DELAY_SECONDS = 15
OFFER_VERIFY_MAX_ATTEMPTS = 80
OFFER_VERIFY_MAX_SECONDS = 20 * 60
SAFE_INVENTORY_SYNC_STATUSES = {
    "watching",
    "floor_limited",
    "delivery_advantage",
    "cooldown",
    "floor_only",
    "no_competitor",
}

_INSTALLED = False
_ORIGINALS: dict[str, Any] = {}
_CLASSIC_ORIGINALS: dict[str, Any] = {}


def _money(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _clamp_preorder(value: object) -> int:
    try:
        days = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        days = 0
    return max(0, min(60, days))


def _reactivate_apply(
    *,
    state: FastDumpingState,
    job: FastDumpingJob,
    decision: dict[str, Any],
    reason: str,
) -> None:
    job.status = "queued_apply"
    job.completed_at = None
    job.agent_id = None
    job.lease_until = None
    job.lease_token = None
    job.not_before_at = None
    job.error_code = None
    job.error_message = None
    job.decision_json = decision
    job.state_version = state.state_version
    state.active_job_id = job.id
    state.status = "queued_apply"
    state.status_reason = reason
    state.next_scan_at = None
    state.last_error_code = None
    state.last_error_message = None


def _inventory_decision(job: FastDumpingJob, state: FastDumpingState, stock: int) -> dict[str, Any]:
    decision = dict(job.decision_json or {})
    target = decision.get("target_price_kzt")
    if target in (None, ""):
        target = _money(state.own_price_kzt or state.target_price_kzt)
    decision.update(
        {
            "fulfillment_mode": "inventory",
            "source_kind": "inventory",
            "stock_count": int(stock),
            "preorder_days": 0,
            "target_price_kzt": target,
        }
    )
    return decision


def _supplier_decision(
    *,
    state: FastDumpingState,
    policy: FastDumpingPolicy,
    source: Any,
) -> dict[str, Any]:
    floor = calculate_safe_floor(
        unit_cost_kzt=source.unit_cost_kzt,
        minimum_profit_kzt=Decimal(policy.minimum_profit_kzt),
    )
    competitor = state.competitor_price_kzt
    if competitor is None:
        target = floor
    else:
        target = max(
            floor,
            max(Decimal("1"), Decimal(competitor) - Decimal(policy.undercut_step_kzt)),
        )
    own = state.own_price_kzt
    if own is not None and not policy.allow_price_raise and target > own:
        target = max(floor, own)
    preorder = max(1, _clamp_preorder(source.delivery_days))
    return {
        "safe_floor_kzt": _money(floor),
        "competitor_price_kzt": _money(competitor),
        "own_price_kzt": _money(own),
        "target_price_kzt": _money(target),
        "status": "preorder_ready",
        "reason": (
            f"FIFO закончился. Fast Dumping переключает SKU на предзаказ поставщика "
            f"{source.name}: {preorder} дн., виртуальный остаток "
            f"{SUPPLIER_PREORDER_STOCK_COUNT}."
        ),
        "write_allowed": True,
        "stock_count": int(SUPPLIER_PREORDER_STOCK_COUNT),
        "preorder_days": preorder,
        "fulfillment_mode": "preorder",
        "source_kind": "supplier",
        "source_name": source.name,
    }


def _off_decision(state: FastDumpingState) -> dict[str, Any]:
    return {
        "safe_floor_kzt": None,
        "competitor_price_kzt": _money(state.competitor_price_kzt),
        "own_price_kzt": _money(state.own_price_kzt),
        "target_price_kzt": _money(state.own_price_kzt),
        "status": "zero_state",
        "reason": "FIFO закончился и доступного поставщика нет: SKU переводится в realtime 0/0.",
        "write_allowed": True,
        "stock_count": 0,
        "preorder_days": 0,
        "fulfillment_mode": "off",
        "source_kind": None,
    }


def _complete_scan_v2(
    db: Session,
    *,
    workspace_id: int,
    job_id: int,
    agent_id: str,
    lease_token: str,
    succeeded: bool,
    market_payload: dict[str, Any] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> dict[str, Any]:
    original = _ORIGINALS["complete_scan"]
    result = original(
        db,
        workspace_id=workspace_id,
        job_id=job_id,
        agent_id=agent_id,
        lease_token=lease_token,
        succeeded=succeeded,
        market_payload=market_payload,
        error_code=error_code,
        error_message=error_message,
    )
    if not succeeded:
        return result

    job = db.get(FastDumpingJob, job_id)
    if job is None or job.workspace_id != workspace_id:
        return result
    state = svc._lock_state(db, workspace_id=workspace_id, product_id=job.product_id)
    policy = workspace_row(db, FastDumpingPolicy, job.policy_id, workspace_id)
    product = workspace_row(db, Product, job.product_id, workspace_id)
    if state is None or policy is None or product is None or not policy.enabled or not product.sale_enabled:
        return result

    stock = physical_stock_count(db, product_id=product.id)
    source = resolve_cost_source(db, product_id=product.id, inventory_first=True)
    from .preorder_modes import preorder_item, monitored_preorder_source
    manual_item = preorder_item(db, product)
    if (state.market_context_ok and manual_item is not None and state.own_price_kzt is None
            and not (manual_item.offers_json or {}).get("stock_mode")):
        # Absence can be a manual cabinet removal. Never recreate an offer
        # from a supplier snapshot; only an explicit preorder command may do it.
        svc._finish_without_write(state=state, job=job, policy=policy, status="own_offer_missing",
            reason="Наша продажа не найдена. Для восстановления используйте «Выставить снова» в предзаказе.", now=svc.utcnow())
        state.automatic_writes_paused = True
        state.pause_reason = state.status_reason
        state.next_scan_at = None
        return {"status": state.status, "queued_apply": False}
    if stock <= 0 and manual_item is not None and not (manual_item.offers_json or {}).get("stock_mode"):
        source = monitored_preorder_source(db, product, source)

    if stock <= 0 and manual_item is not None and not (manual_item.offers_json or {}).get("stock_mode") and source is None:
        svc._finish_without_write(state=state, job=job, policy=policy, status="awaiting_supplier_refresh",
            reason="Ожидается свежая подтверждённая цена и доставка Ozon. Цена предзаказа сохранена.", now=svc.utcnow())
        return {"status": state.status, "queued_apply": False}

    if stock > 0 and source is not None and source.kind == "inventory":
        state.inventory_on_hand = stock
        state.desired_stock_count = stock
        state.source_kind = "inventory"
        confirmed = db.scalar(select(FastDumpingJob).where(
            FastDumpingJob.workspace_id == workspace_id,
            FastDumpingJob.product_id == product.id,
            FastDumpingJob.status == "applied",
        ).order_by(FastDumpingJob.completed_at.desc(), FastDumpingJob.id.desc()).limit(1))
        was_preorder = confirmed is not None and (confirmed.decision_json or {}).get("fulfillment_mode") == "preorder"
        if (manual_item is not None and state.own_price_kzt is not None
                and state.own_price_kzt < calculate_safe_floor(unit_cost_kzt=source.unit_cost_kzt,
                    minimum_profit_kzt=Decimal(policy.minimum_profit_kzt))):
            # A warehouse batch can cost more than the former supplier offer.
            # Keep the safe price decision instead of endlessly retrying an
            # inventory-only transition at the old price below FIFO floor.
            if result.get("queued_apply"):
                job.decision_json = _inventory_decision(job, state, stock)
            return result
        if ((str(job.reason or "").startswith("inventory_priority:") or was_preorder)
                and not state.automatic_writes_paused and state.market_context_ok
                and state.own_price_kzt is not None):
            decision = _inventory_decision(job, state, stock)
            decision.update(inventory_sync_only=True, inventory_transition_priority=True,
                            target_price_kzt=str(state.own_price_kzt))
            job.reason = "inventory_priority:confirmed_preorder_to_fifo"
            _reactivate_apply(state=state, job=job, decision=decision,
                              reason="Приоритетный переход на физический остаток CRM, preOrder=0.")
            return {"status": state.status, "queued_apply": True, "decision": decision}
        if result.get("queued_apply"):
            job.decision_json = _inventory_decision(job, state, stock)
            return result
        if state.status in SAFE_INVENTORY_SYNC_STATUSES and state.own_price_kzt is not None:
            decision = _inventory_decision(job, state, stock)
            _reactivate_apply(
                state=state,
                job=job,
                decision=decision,
                reason=(
                    "Цена не требует нового движения, но Fast Agent сверит realtime "
                    "stockCount/preOrder с Kaspi перед следующим write."
                ),
            )
            return {"status": state.status, "queued_apply": True, "decision": decision}
        return result

    if source is not None and source.kind == "supplier":
        if manual_item is not None and (state.automatic_writes_paused or not state.market_context_ok or state.own_price_kzt is None):
            return result
        if policy.pricing_mode == "automation" and (state.automatic_writes_paused or not state.market_context_ok or state.own_price_kzt is None):
            return result
        if policy.pricing_mode == "automation":
            from .full_automation_service import observe_sales
            observe_sales(db, policy=policy, state=state)
        decision = _supplier_decision(state=state, policy=policy, source=source)
        if manual_item is not None:
            decision["stock_count"] = int(manual_item.stock_count)
        if policy.pricing_mode == "automation" and decision["status"] == "automation_market_incomplete":
            state.status = decision["status"]; state.status_reason = decision["reason"]
            return {"status":state.status, "queued_apply":False}
        state.inventory_on_hand = 0
        state.desired_stock_count = int(SUPPLIER_PREORDER_STOCK_COUNT)
        state.source_kind = "supplier"
        state.source_name = source.name
        state.source_cost_kzt = source.unit_cost_kzt
        state.safe_floor_kzt = Decimal(str(decision["safe_floor_kzt"]))
        state.target_price_kzt = Decimal(str(decision["target_price_kzt"]))
        state.decision_status = "preorder_ready"
        if policy.pricing_mode == "automation":
            confirmed = db.scalar(select(FastDumpingJob).where(FastDumpingJob.workspace_id == workspace_id,
                FastDumpingJob.product_id == product.id, FastDumpingJob.status == "applied")
                .order_by(FastDumpingJob.completed_at.desc(), FastDumpingJob.id.desc()).limit(1))
            previous = (confirmed.decision_json or {}) if confirmed is not None else {}
            if (confirmed is not None and svc._aware(confirmed.completed_at) is not None
                    and svc.utcnow() - svc._aware(confirmed.completed_at) < timedelta(seconds=300)
                    and previous.get("fulfillment_mode") == "preorder"
                    and previous.get("preorder_days") == decision["preorder_days"]
                    and Decimal(str(previous.get("target_price_kzt") or 0)) == Decimal(str(decision["target_price_kzt"]))):
                state.status = "watching"; state.status_reason = decision["reason"]
                return {"status":state.status,"queued_apply":False}
            cooldown = svc._next_write_allowed_at(state, policy)
            if cooldown is not None and svc.utcnow() < cooldown:
                state.status = "cooldown"; state.status_reason = decision["reason"]
                return {"status":state.status,"queued_apply":False}
        _reactivate_apply(
            state=state,
            job=job,
            decision=decision,
            reason=decision["reason"],
        )
        return {"status": state.status, "queued_apply": True, "decision": decision}

    from .fast_dumping_supply_guard import disable_empty_products
    if disable_empty_products(db, workspace_id, {product.id}):
        return {"status": "paused", "queued_apply": False}
    decision = _off_decision(state)
    state.inventory_on_hand = 0
    state.desired_stock_count = 0
    state.source_kind = None
    state.source_name = None
    state.source_cost_kzt = None
    state.safe_floor_kzt = None
    state.decision_status = "zero_state"
    _reactivate_apply(
        state=state,
        job=job,
        decision=decision,
        reason=decision["reason"],
    )
    return {"status": state.status, "queued_apply": True, "decision": decision}


def _stale_offer_job(
    *,
    state: FastDumpingState,
    job: FastDumpingJob,
    reason: str,
) -> dict[str, Any]:
    now = svc.utcnow()
    job.status = "stale"
    job.error_code = "stale_offer_state"
    job.error_message = reason
    job.completed_at = now
    job.lease_until = None
    job.lease_token = None
    job.not_before_at = None
    if state.active_job_id == job.id:
        state.active_job_id = None
    state.state_version += 1
    state.status = "stale"
    state.status_reason = reason
    state.last_error_code = "stale_offer_state"
    state.last_error_message = reason
    state.next_scan_at = now
    return {"ready": False, "stale": True, "reason": reason}


def _prepare_apply_v2(
    db: Session,
    *,
    workspace_id: int,
    job_id: int,
    agent_id: str,
    lease_token: str,
) -> dict[str, Any]:
    job = db.get(FastDumpingJob, job_id)
    mode = str((job.decision_json or {}).get("fulfillment_mode") or "inventory") if job else "inventory"
    inventory_sync_only = bool(job and (job.decision_json or {}).get("inventory_sync_only"))
    if mode == "inventory" and not inventory_sync_only:
        result = _ORIGINALS["prepare_apply"](
            db,
            workspace_id=workspace_id,
            job_id=job_id,
            agent_id=agent_id,
            lease_token=lease_token,
        )
        if result.get("ready"):
            result["fulfillment_mode"] = "inventory"
            result["preorder_days"] = 0
        return result

    job = svc._validate_lease(
        job,
        workspace_id=workspace_id,
        agent_id=agent_id,
        lease_token=lease_token,
        expected_status="leased_apply",
    )
    state = svc._lock_state(db, workspace_id=workspace_id, product_id=job.product_id)
    policy = workspace_row(db, FastDumpingPolicy, job.policy_id, workspace_id)
    product = workspace_row(db, Product, job.product_id, workspace_id)
    if state is None or policy is None or product is None:
        raise ValueError("Fast dumping product state is inconsistent")
    if state.active_job_id != job.id or state.state_version != job.state_version:
        return _stale_offer_job(state=state, job=job, reason="Realtime offer-state уже заменён новой версией.")
    if not policy.enabled or not product.sale_enabled or state.automatic_writes_paused:
        return _stale_offer_job(state=state, job=job, reason="Товар или realtime Fast Dumping сейчас выключен.")

    stock = physical_stock_count(db, product_id=product.id)
    source = resolve_cost_source(db, product_id=product.id, inventory_first=True)
    from .preorder_modes import preorder_item, monitored_preorder_source
    manual_item = preorder_item(db, product)
    if stock <= 0 and manual_item is not None and not (manual_item.offers_json or {}).get("stock_mode"):
        source = monitored_preorder_source(db, product, source)
    if (stock <= 0 and manual_item is not None and not (manual_item.offers_json or {}).get("stock_mode")
            and not (manual_item.offers_json or {}).get("dump_enabled")):
        return _stale_offer_job(state=state, job=job, reason="Предзаказ сохраняет заданную цену; демпинг выключен.")
    decision = dict(job.decision_json or {})
    if mode == "inventory":
        target = Decimal(str(decision.get("target_price_kzt") or 0))
        if (stock <= 0 or stock != int(decision.get("stock_count") or 0)
                or source is None or source.kind != "inventory"
                or not state.market_context_ok or state.own_price_kzt != target):
            return _stale_offer_job(state=state, job=job, reason="FIFO или подтверждённая цена изменились перед синхронизацией наличия.")
        floor = calculate_safe_floor(unit_cost_kzt=source.unit_cost_kzt,
            minimum_profit_kzt=Decimal(policy.minimum_profit_kzt))
        if target < floor:
            return _stale_offer_job(state=state, job=job, reason="Текущая цена ниже безопасного floor; синхронизация наличия отложена до пересчёта цены.")
        cooldown = svc._next_write_allowed_at(state, policy)
        if (cooldown is not None and svc.utcnow() < cooldown
                and not decision.get("inventory_transition_priority")):
            job.status = "queued_apply"
            job.agent_id = None
            job.lease_token = None
            job.lease_until = None
            job.not_before_at = cooldown
            state.status = "queued_apply"
            state.next_scan_at = cooldown
            state.status_reason = "Синхронизация наличия ожидает окончания интервала записи."
            return {"ready": False, "cooldown": True, "reason": state.status_reason}
        preorder = 0
        desired_stock = stock
        state.safe_floor_kzt = floor
        state.source_kind = "inventory"
    elif mode == "preorder":
        if stock > 0 or source is None or source.kind != "supplier":
            return _stale_offer_job(
                state=state,
                job=job,
                reason="Источник изменился после scan: предзаказ больше не является актуальным режимом.",
            )
        preorder = max(1, _clamp_preorder(source.delivery_days))
        if preorder != int(decision.get("preorder_days") or 0):
            return _stale_offer_job(
                state=state,
                job=job,
                reason=(
                    f"Срок поставщика изменился после scan: было {decision.get('preorder_days')}, "
                    f"сейчас {preorder}. Выполняется новый scan."
                ),
            )
        if manual_item is not None:
            current = _supplier_decision(state=state, policy=policy, source=source)
            if (svc._aware(state.last_scanned_at) is None
                    or svc.utcnow() - svc._aware(state.last_scanned_at) > timedelta(seconds=300)
                    or not state.market_context_ok or not current.get("write_allowed")
                    or Decimal(str(current.get("target_price_kzt") or 0)) != Decimal(str(decision.get("target_price_kzt") or 0))
                    or int(decision.get("stock_count") or 0) != int(manual_item.stock_count)
                    or Decimal(str(decision.get("target_price_kzt") or 0)) < Decimal(str(current["safe_floor_kzt"]))):
                return _stale_offer_job(state=state, job=job, reason="Цена, остаток или экономика предзаказа изменились; нужен новый scan.")
        if policy.pricing_mode == "automation":
            if svc._aware(state.last_scanned_at) is None or svc.utcnow() - svc._aware(state.last_scanned_at) > timedelta(seconds=300):
                return _stale_offer_job(state=state, job=job, reason="Рынок устарел; нужна новая проверка автоматизации.")
            current = _supplier_decision(state=state, policy=policy, source=source)
            if (not state.market_context_ok or current["status"] == "automation_market_incomplete"
                    or Decimal(str(current.get("target_price_kzt") or 0)) != Decimal(str(decision.get("target_price_kzt") or 0))
                    or Decimal(str(decision.get("target_price_kzt") or 0)) < Decimal(str(current["safe_floor_kzt"]))):
                return _stale_offer_job(state=state, job=job, reason="Экономика или рынок автоматизации изменились; нужна новая проверка.")
            cooldown = svc._next_write_allowed_at(state, policy)
            if cooldown is not None and svc.utcnow() < cooldown:
                svc._finish_without_write(state=state, job=job, policy=policy, status="cooldown", reason="Ожидается интервал записи цены.", now=svc.utcnow())
                return {"ready":False,"cooldown":True}
        desired_stock = int(manual_item.stock_count) if manual_item is not None else int(SUPPLIER_PREORDER_STOCK_COUNT)
        state.source_kind = "supplier"
        state.source_name = source.name
        state.source_cost_kzt = source.unit_cost_kzt
    else:
        if stock > 0 or source is not None:
            return _stale_offer_job(
                state=state,
                job=job,
                reason="Появился FIFO или поставщик; zero-state отменён и будет пересчитан.",
            )
        preorder = 0
        desired_stock = 0

    if desired_stock > 0:
        blocked = svc.block_unprofitable_write(
            state=state,
            job=job,
            policy=policy,
            target_price=svc._decimal(decision.get("target_price_kzt"), field="target_price_kzt"),
            unit_cost=source.unit_cost_kzt,
            now=svc.utcnow(),
        )
        if blocked is not None:
            return blocked

    state.status = "applying"
    state.status_reason = (
        "Fast Agent сверяет текущее Merchant offer-state перед единственной realtime mutation."
    )
    state.inventory_on_hand = stock
    state.desired_stock_count = desired_stock
    return {
        "ready": True,
        "job_id": job.id,
        "lease_token": job.lease_token,
        "state_version": state.state_version,
        "sku": product.merchant_sku or product.kaspi_product_id,
        "model": state.product_model or product.name,
        "city_id": policy.city_id,
        "zone_id": policy.zone_id,
        "target_price_kzt": decision.get("target_price_kzt"),
        "stock_count": desired_stock,
        "preorder_days": preorder,
        "fulfillment_mode": mode,
    }


def _complete_apply_v2(
    db: Session,
    *,
    workspace_id: int,
    job_id: int,
    agent_id: str,
    lease_token: str,
    write_payload: dict[str, Any],
) -> dict[str, Any]:
    effective_stock = write_payload.get("effective_stock_count")
    if effective_stock is not None:
        job = svc._validate_lease(
            db.get(FastDumpingJob, job_id), workspace_id=workspace_id,
            agent_id=agent_id, lease_token=lease_token, expected_status="leased_apply",
        )
        decision = dict(job.decision_json or {})
        requested_stock = int(decision.get("stock_count") or 0)
        if (decision.get("fulfillment_mode", "inventory") != "inventory"
                or not isinstance(effective_stock, int) or isinstance(effective_stock, bool)
                or not 0 < effective_stock <= requested_stock):
            raise ValueError("Invalid effective inventory stock")
        decision["crm_stock_count"] = requested_stock
        decision["stock_count"] = effective_stock
        job.decision_json = decision
    result = _ORIGINALS["complete_apply"](
        db,
        workspace_id=workspace_id,
        job_id=job_id,
        agent_id=agent_id,
        lease_token=lease_token,
        write_payload=write_payload,
    )
    job = db.get(FastDumpingJob, job_id)
    state = svc._lock_state(db, workspace_id=workspace_id, product_id=(job.product_id if job else -1))
    if job is None or state is None:
        return result
    if write_payload.get("error_code") == "manual_offer_removed":
        state.automatic_writes_paused = True
        state.pause_reason = str(write_payload.get("error_message"))
        state.status = "paused"
        state.status_reason = state.pause_reason
        state.next_scan_at = None
        product = db.get(Product, job.product_id)
        product.sale_enabled = False
        product.sale_state_overridden = True
        return result
    if bool(write_payload.get("accepted")) and not bool(write_payload.get("verified")):
        verify_at = svc.utcnow() + timedelta(seconds=OFFER_VERIFY_DELAY_SECONDS)
        job.not_before_at = verify_at
        state.next_scan_at = verify_at
        state.status = "verifying"
        state.status_reason = (
            "Kaspi принял realtime offer-state. Один SKU остаётся single-flight; "
            "Merchant BFF будет проверен через 15 секунд."
        )
        if write_payload.get("error_code") == "waiting_existing_operation":
            state.status_reason = (
                "Kaspi уже обрабатывает предыдущую mutation этого SKU. Новый write не отправлен; "
                "Fast Dumping ждёт завершения single-flight операции."
            )
    elif not bool(write_payload.get("accepted")) and write_payload.get("error_code") in {
        "kaspi_stock_lower_than_crm",
        "kaspi_zero_vs_crm_stock",
        "kaspi_offer_read_failed",
    }:
        state.status = "verification_retry"
        state.status_reason = str(write_payload.get("error_message") or "Расхождение offer-state Kaspi и CRM")
        state.last_error_code = str(write_payload.get("error_code"))
        state.last_error_message = state.status_reason
        policy = db.get(FastDumpingPolicy, job.policy_id)
        retry_seconds = max(60, svc._policy_interval_seconds(policy)) if policy else 300
        state.next_scan_at = svc.utcnow() + timedelta(seconds=retry_seconds)
    return result


def _serialize_claimed_job_v2(
    db: Session,
    *,
    job: FastDumpingJob,
    workspace_id: int,
) -> dict[str, Any]:
    payload = _ORIGINALS["serialize_claimed_job"](
        db,
        job=job,
        workspace_id=workspace_id,
    )
    if payload.get("stage") == "verify":
        decision = dict(job.decision_json or {})
        payload.update(
            {
                "target_price_kzt": decision.get("target_price_kzt"),
                "target_stock_count": decision.get("stock_count"),
                "target_preorder_days": decision.get("preorder_days", 0),
                "fulfillment_mode": decision.get("fulfillment_mode", "inventory"),
            }
        )
    return payload


def _complete_verification_v2(
    db: Session,
    *,
    workspace_id: int,
    job_id: int,
    agent_id: str,
    lease_token: str,
    observed_own_price_kzt: object,
    verification_succeeded: bool = True,
    error_code: str | None = None,
    error_message: str | None = None,
) -> dict[str, Any]:
    job = db.get(FastDumpingJob, job_id)
    state = svc._lock_state(db, workspace_id=workspace_id, product_id=job.product_id) if job else None
    if (
        job is not None
        and state is not None
        and not verification_succeeded
        and error_code == "kaspi_operation_in_progress"
    ):
        svc._validate_lease(
            job,
            workspace_id=workspace_id,
            agent_id=agent_id,
            lease_token=lease_token,
            expected_status="leased_verify",
        )
        write_json = dict(job.write_json or {})
        attempts = int(write_json.get("offer_verify_attempts") or 0) + 1
        write_json["offer_verify_attempts"] = attempts
        if error_message:
            write_json["last_offer_verify"] = str(error_message)[:2000]
        job.write_json = write_json
        # Long-running Kaspi mutations must not consume the single Agent on
        # a fixed 15-second loop. Keep the original wall-clock safety limit.
        now = svc.utcnow()
        started = svc._aware(state.last_applied_at) or svc._aware(job.created_at) or now
        elapsed = max(0, (now - started).total_seconds())
        if attempts <= OFFER_VERIFY_MAX_ATTEMPTS and elapsed < OFFER_VERIFY_MAX_SECONDS:
            delay = 30 if attempts == 1 else 60 if attempts == 2 else 120 if attempts < 6 else 180
            delay = min(delay, max(1, int(OFFER_VERIFY_MAX_SECONDS - elapsed)))
            verify_at = now + timedelta(seconds=delay)
            job.status = "queued_verify"
            job.agent_id = None
            job.lease_until = None
            job.lease_token = None
            job.not_before_at = verify_at
            state.status = "verifying"
            state.status_reason = (
                f"Kaspi mutation IN_PROGRESS (проверка {attempts}, ожидание {int(elapsed)} с). "
                f"Следующая проверка через {delay} с; новый write по SKU заблокирован."
            )
            state.next_scan_at = verify_at
            return {"status": state.status, "verified": False, "pending": True, "verify_at": verify_at}

    result = _ORIGINALS["complete_verification"](
        db,
        workspace_id=workspace_id,
        job_id=job_id,
        agent_id=agent_id,
        lease_token=lease_token,
        observed_own_price_kzt=observed_own_price_kzt,
        verification_succeeded=verification_succeeded,
        error_code=error_code,
        error_message=error_message,
    )
    job = db.get(FastDumpingJob, job_id)
    if job is not None:
        state = svc._lock_state(db, workspace_id=workspace_id, product_id=job.product_id)
        if state is not None:
            # Preserve the normal interval after success; persistent mismatches
            # must not immediately reclaim the worker ahead of other products.
            if not verification_succeeded:
                state.last_error_code = error_code or "offer_state_mismatch"
                state.last_error_message = error_message
                state.status_reason = (
                    "Kaspi offer-state не совпал с желаемым после завершения mutation. "
                    "CRM повторит scan по выбранному интервалу; детали показаны в Fast Dumping."
                )
    return result


def _fast_policy_enabled(db: Session, *, product_id: int) -> bool:
    try:
        policy = db.scalar(
            select(FastDumpingPolicy).where(
                FastDumpingPolicy.product_id == product_id,
                FastDumpingPolicy.enabled.is_(True),
            )
        )
        return policy is not None
    except Exception:
        return False


def _sync_product_inventory_to_feed_v2(
    db: Session,
    *,
    product_id: int,
    reason: str,
) -> dict[str, int | str | None]:
    if _fast_policy_enabled(db, product_id=product_id):
        stock = physical_stock_count(db, product_id=product_id)
        return {
            "stock_count": stock,
            "xml_state": "fast_realtime_owned",
            "supplier_job_id": None,
        }
    return _CLASSIC_ORIGINALS["sync_product_inventory_to_feed"](
        db,
        product_id=product_id,
        reason=reason,
    )


def install_fast_dumping_offer_runtime() -> None:
    global _INSTALLED
    if _INSTALLED:
        return
    _INSTALLED = True
    for name in (
        "complete_scan",
        "prepare_apply",
        "complete_apply",
        "complete_verification",
        "serialize_claimed_job",
    ):
        _ORIGINALS[name] = getattr(svc, name)
    svc.complete_scan = _complete_scan_v2
    svc.prepare_apply = _prepare_apply_v2
    svc.complete_apply = _complete_apply_v2
    svc.complete_verification = _complete_verification_v2
    svc.serialize_claimed_job = _serialize_claimed_job_v2

    _CLASSIC_ORIGINALS["sync_product_inventory_to_feed"] = classic_dumping.sync_product_inventory_to_feed
    classic_dumping.sync_product_inventory_to_feed = _sync_product_inventory_to_feed_v2
