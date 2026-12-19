from __future__ import annotations

from datetime import UTC, datetime, timedelta
from math import ceil
import os
from threading import Lock
from time import monotonic
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .auth import require_service_token
from .db import get_unscoped_db
from .fast_dumping_service import (
    SCAN_CLAIM_WAIT_KEY,
    claim_job,
    complete_apply,
    complete_scan,
    complete_verification,
    defer_backlogged_scan_write,
    prepare_apply,
    serialize_claimed_job,
)
from .fast_dumping_diagnostics import trace_fast_operation
from .fast_dumping_uow import fast_unit_of_work
from .models import Product
from .product_images import normalize_product_image_url
from .workspace_context import LEGACY_WORKSPACE_ID, current_workspace_id, workspace_context
from .workspace_models import KaspiAccountCredential


class FastAgentIdentity(BaseModel):
    agent_id: str = Field(min_length=1, max_length=255)
    workspace_id: int = Field(default=LEGACY_WORKSPACE_ID, ge=1)
    hostname: str | None = Field(default=None, max_length=255)
    platform: str | None = Field(default=None, max_length=500)
    version: str | None = Field(default=None, max_length=64)
    concurrency: int = Field(default=1, ge=1, le=8)
    merchant_uid: str = Field(min_length=1, max_length=128)
    queue_lane: Literal["all", "scan", "offer"] = "all"


class FastAgentHeartbeat(FastAgentIdentity):
    status: str = Field(default="online", max_length=32)


class FastScanComplete(BaseModel):
    agent_id: str = Field(min_length=1, max_length=255)
    workspace_id: int = Field(ge=1)
    lease_token: str = Field(min_length=16, max_length=64)
    status: Literal["succeeded", "failed"]
    market: dict = Field(default_factory=dict)
    error_code: str | None = Field(default=None, max_length=128)
    error_message: str | None = Field(default=None, max_length=4000)


class FastPrepareApply(BaseModel):
    respects_removed_offer: bool = False
    agent_id: str = Field(min_length=1, max_length=255)
    workspace_id: int = Field(ge=1)
    lease_token: str = Field(min_length=16, max_length=64)


class FastApplyComplete(FastPrepareApply):
    accepted: bool = False
    verified: bool = False
    status_code: int | None = Field(default=None, ge=100, le=599)
    operation_id: str | None = Field(default=None, max_length=255)
    latency_seconds: float = Field(default=0, ge=0, le=3600)
    observed_own_price_kzt: str | None = Field(default=None, max_length=64)
    effective_stock_count: int | None = Field(default=None, ge=1)
    session_refreshed: bool = False
    error_code: str | None = Field(default=None, max_length=128)
    error_message: str | None = Field(default=None, max_length=2000)


class FastVerifyComplete(FastPrepareApply):
    status: Literal["succeeded", "failed"] = "succeeded"
    observed_own_price_kzt: str | None = Field(default=None, max_length=64)
    error_code: str | None = Field(default=None, max_length=128)
    error_message: str | None = Field(default=None, max_length=2000)


class FastPhotoComplete(BaseModel):
    agent_id: str = Field(min_length=1, max_length=255)
    workspace_id: int = Field(ge=1)
    lease_token: str = Field(min_length=16, max_length=64)
    status: Literal["succeeded", "failed"]
    image_url: str | None = Field(default=None, max_length=2048)
    error_code: str | None = Field(default=None, max_length=128)
    error_message: str | None = Field(default=None, max_length=1000)
    retry_after_seconds: int = Field(default=21600, ge=60, le=86400)


router = APIRouter(
    prefix="/api/fast-dumping-agent",
    tags=["fast-dumping-agent"],
    dependencies=[Depends(require_service_token)],
)

_HEARTBEATS: dict[tuple[int, str], dict] = {}
_HEARTBEATS_LOCK = Lock()
_ONLINE_FOR = timedelta(seconds=45)
_MAX_HEARTBEATS = 32
_AGENT_GUARD_LOCK = Lock()
_MIN_CLAIM_INTERVAL_SECONDS = 2.0
_IDLE_CLAIM_INTERVAL_SECONDS = 60.0
_CLAIM_NOT_BEFORE: dict[int, float] = {}
_LANE_IDLE_UNTIL: dict[tuple[int, str], float] = {}
_LANE_IDLE_SECONDS = 10.0
_CLAIMS_IN_FLIGHT: set[int] = set()
_PHOTO_LEASE_SECONDS = 30 * 60
_PHOTO_CACHE_REUSE_LIMIT = 100
_PHOTO_MAX_ATTEMPTS = 2


def _now() -> datetime:
    return datetime.now(UTC)


def _touch_agent(
    payload: FastAgentIdentity, *, status: str = "online", role: Literal["heartbeat", "worker", "photo"] = "heartbeat"
) -> dict:
    checked_at = _now()
    key = (payload.workspace_id, payload.agent_id)
    record = {
        "agent_id": payload.agent_id,
        "workspace_id": payload.workspace_id,
        "hostname": payload.hostname,
        "platform": payload.platform,
        "version": payload.version,
        "concurrency": payload.concurrency,
        "merchant_uid": payload.merchant_uid,
        "status": status,
        "last_seen_at": checked_at,
        "role": role,
        "claim_lane": payload.queue_lane if role == "worker" else None,
        "last_claim_at": checked_at if role == "worker" else None,
        "first_seen_at": checked_at,
    }
    with _HEARTBEATS_LOCK:
        previous = _HEARTBEATS.get(key)
        if (previous and previous["role"] == record["role"]
                and checked_at - previous["last_seen_at"] <= 2 * _ONLINE_FOR):
            record["first_seen_at"] = previous["first_seen_at"]
        if role == "photo" and previous is not None:
            record["claim_lane"] = previous.get("claim_lane")
            record["last_claim_at"] = previous.get("last_claim_at")
        _HEARTBEATS[key] = record
        if len(_HEARTBEATS) > _MAX_HEARTBEATS:
            oldest = sorted(
                _HEARTBEATS,
                key=lambda key: _HEARTBEATS[key]["last_seen_at"],
            )[: len(_HEARTBEATS) - _MAX_HEARTBEATS]
            for key in oldest:
                _HEARTBEATS.pop(key, None)
    return record


def _status_payload(workspace_id: int) -> dict:
    checked_at = _now()
    with _HEARTBEATS_LOCK:
        agents = [
            dict(record)
            for (record_workspace, _agent_id), record in _HEARTBEATS.items()
            if record_workspace == workspace_id
        ]
    agents.sort(key=lambda item: item["last_seen_at"], reverse=True)
    for item in agents:
        item["online"] = item["last_seen_at"] >= checked_at - _ONLINE_FOR
    return {
        "workspace_id": workspace_id,
        "online": any(item["online"] for item in agents),
        "agents": agents,
        "checked_at": checked_at,
        "stalled_lanes": stalled_agent_workers(checked_at=checked_at, threshold=claim_stall_threshold()).get(workspace_id, ()),
    }


def claim_stall_threshold() -> timedelta:
    raw = os.getenv("FAST_AGENT_CLAIM_STALL_MINUTES", "5")
    try:
        minutes = max(5, min(60, int(raw)))
    except ValueError:
        minutes = 5
    return timedelta(minutes=minutes)


def stalled_agent_workers(*, checked_at: datetime, threshold: timedelta) -> dict[int, tuple[str, ...]]:
    """Find live heartbeat streams whose work lanes stopped checking in."""
    with _HEARTBEATS_LOCK:
        records = list(_HEARTBEATS.values())
    latest_heartbeats: dict[int, dict] = {}
    last_claims: dict[tuple[int, str], datetime] = {}
    for record in records:
        workspace_id = record["workspace_id"]
        last_seen = record["last_seen_at"]
        claim_at = record.get("last_claim_at")
        if claim_at is not None:
            key = (workspace_id, record["claim_lane"])
            last_claims[key] = max(claim_at, last_claims.get(key, claim_at))
        if (record["role"] == "heartbeat" and record["status"] == "online"
                and checked_at - last_seen <= _ONLINE_FOR):
            previous = latest_heartbeats.get(workspace_id)
            if previous is None or last_seen > previous["last_seen_at"]:
                latest_heartbeats[workspace_id] = record

    stalled = {}
    for workspace_id, record in latest_heartbeats.items():
        lanes = ("scan", "offer") if record["concurrency"] > 1 else ("all",)
        first_seen = record["first_seen_at"]
        missing = tuple(
            lane for lane in lanes
            if checked_at - max(first_seen, last_claims.get((workspace_id, lane), first_seen)) >= threshold
        )
        if missing:
            stalled[workspace_id] = missing
    return stalled


def _conflict(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=409, detail=str(exc))


def _validate_workspace_merchant(
    db: Session,
    *,
    workspace_id: int,
    merchant_uid: str,
) -> None:
    credential = db.scalar(
        select(KaspiAccountCredential).where(
            KaspiAccountCredential.workspace_id == workspace_id
        )
    )
    if credential is None:
        raise ValueError("В выбранном workspace не настроен аккаунт Kaspi")
    if credential.partner_id.strip() != merchant_uid.strip():
        raise ValueError(
            "Merchant UID Fast Agent не совпадает с Kaspi Partner ID выбранного workspace"
        )


def _reserve_claim_slot(workspace_id: int, *, queue_lane: str = "all", now: float | None = None) -> int:
    """Allow one bounded claim stream per workspace, including old agents."""

    checked_at = monotonic() if now is None else now
    with _AGENT_GUARD_LOCK:
        not_before = max(_CLAIM_NOT_BEFORE.get(workspace_id, 0.0),
                         _LANE_IDLE_UNTIL.get((workspace_id, queue_lane), 0.0))
        if not_before > checked_at:
            return max(1, int(not_before - checked_at + 0.999))
        _CLAIM_NOT_BEFORE[workspace_id] = checked_at + _MIN_CLAIM_INTERVAL_SECONDS
    return 0


def _defer_claims(
    workspace_id: int,
    *,
    seconds: float,
    queue_lane: str = "all",
    now: float | None = None,
) -> None:
    checked_at = monotonic() if now is None else now
    with _AGENT_GUARD_LOCK:
        if queue_lane != "all":
            _LANE_IDLE_UNTIL[(workspace_id, queue_lane)] = checked_at + seconds
            return
        _CLAIM_NOT_BEFORE[workspace_id] = max(
            _CLAIM_NOT_BEFORE.get(workspace_id, 0.0),
            checked_at + max(_MIN_CLAIM_INTERVAL_SECONDS, seconds),
        )


def _acquire_claim_execution(workspace_id: int) -> bool:
    """Keep one database-backed claim in flight for each isolated shop."""

    with _AGENT_GUARD_LOCK:
        if workspace_id in _CLAIMS_IN_FLIGHT:
            return False
        _CLAIMS_IN_FLIGHT.add(workspace_id)
        return True


def _release_claim_execution(workspace_id: int) -> None:
    with _AGENT_GUARD_LOCK:
        _CLAIMS_IN_FLIGHT.discard(workspace_id)


def _master_kaspi_product_id(value: str | None) -> str:
    return str(value or "").split("_", 1)[0].strip()


def _shared_product_statement(master_product_id: str):
    escaped = (
        master_product_id.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
    return select(Product).where(
        or_(
            Product.kaspi_product_id == master_product_id,
            Product.kaspi_product_id.like(f"{escaped}\\_%", escape="\\"),
        )
    )


def _shared_products(db: Session, master_product_id: str) -> list[Product]:
    return list(
        db.scalars(
            _shared_product_statement(master_product_id).order_by(Product.id)
        ).all()
    )


def _cached_shared_image(db: Session, master_product_id: str) -> str | None:
    for product in _shared_products(db, master_product_id):
        image_url = normalize_product_image_url(product.image_url)
        if image_url:
            return image_url
    return None


def _apply_shared_image(
    db: Session,
    *,
    master_product_id: str,
    image_url: str,
) -> int:
    updated = 0
    for product in _shared_products(db, master_product_id):
        if product.image_url != image_url:
            product.image_url = image_url
            updated += 1
        product.image_backfill_after = None
        product.image_backfill_lease_token = None
        product.image_backfill_agent_id = None
        product.image_backfill_error = None
    return updated


def _claim_photo_job(
    db: Session,
    *,
    agent_id: str,
) -> dict | None:
    for _ in range(_PHOTO_CACHE_REUSE_LIMIT):
        now = _now()
        product = db.scalar(
            select(Product)
            .where(
                or_(Product.image_url.is_(None), Product.image_url == ""),
                Product.image_backfill_attempts < _PHOTO_MAX_ATTEMPTS,
                or_(
                    Product.image_backfill_after.is_(None),
                    Product.image_backfill_after <= now,
                ),
            )
            # A visible CRM placeholder sets image_backfill_after, so non-null
            # due rows are served before the one-time global catalog backlog.
            .order_by(
                Product.image_backfill_after.is_(None),
                Product.image_backfill_after.desc(),
                Product.id,
            )
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if product is None:
            return None

        master_product_id = _master_kaspi_product_id(product.kaspi_product_id)
        cached_image = _cached_shared_image(db, master_product_id)
        if cached_image:
            _apply_shared_image(
                db,
                master_product_id=master_product_id,
                image_url=cached_image,
            )
            db.flush()
            continue

        lease_token = uuid4().hex
        product.image_backfill_after = now + timedelta(seconds=_PHOTO_LEASE_SECONDS)
        product.image_backfill_lease_token = lease_token
        product.image_backfill_agent_id = agent_id
        product.image_backfill_attempts += 1
        return {
            "product_id": product.id,
            "catalog_workspace_id": product.workspace_id,
            "kaspi_product_id": product.kaspi_product_id,
            "name": product.name,
            "city_id": "196220100",
            "lease_token": lease_token,
        }
    return None


@router.post("/heartbeat")
def heartbeat(
    payload: FastAgentHeartbeat,
    db: Session = Depends(get_unscoped_db),
) -> dict:
    try:
        _validate_workspace_merchant(
            db,
            workspace_id=payload.workspace_id,
            merchant_uid=payload.merchant_uid,
        )
    except ValueError as exc:
        raise _conflict(exc) from exc
    return _touch_agent(payload, status=payload.status)


@router.get("/agents/status")
async def read_agent_status() -> dict:
    return _status_payload(current_workspace_id())


@router.post("/claim")
def claim(
    payload: FastAgentIdentity,
    db: Session = Depends(get_unscoped_db),
) -> dict:
    retry_after = _reserve_claim_slot(payload.workspace_id, queue_lane=payload.queue_lane)
    if retry_after:
        return {
            "job": None,
            "retry_after_seconds": retry_after,
            "throttled": True,
        }
    if not _acquire_claim_execution(payload.workspace_id):
        return {
            "job": None,
            "retry_after_seconds": max(1, int(_MIN_CLAIM_INTERVAL_SECONDS)),
            "throttled": True,
        }
    try:
        with fast_unit_of_work(db, payload.workspace_id), trace_fast_operation("claim", payload.workspace_id, lane=payload.queue_lane) as trace:
            trace.agent_version = payload.version
            trace.concurrency = payload.concurrency
            try:
                _validate_workspace_merchant(
                    db,
                    workspace_id=payload.workspace_id,
                    merchant_uid=payload.merchant_uid,
                )
            except ValueError as exc:
                raise _conflict(exc) from exc
            try:
                with workspace_context(payload.workspace_id):
                    job = claim_job(
                        db,
                        workspace_id=payload.workspace_id,
                        agent_id=payload.agent_id,
                        queue_lane=payload.queue_lane,
                        maintain_queue=False,
                    )
                    result = (
                        None
                        if job is None
                        else serialize_claimed_job(
                            db,
                            job=job,
                            workspace_id=payload.workspace_id,
                        )
                    )
                    db.commit()
                    _touch_agent(payload, role="worker")
                    trace.job_id = None if job is None else job.id
                    trace.outcome = "empty" if job is None else job.status
            except ValueError as exc:
                db.rollback()
                raise _conflict(exc) from exc
            idle_seconds = _IDLE_CLAIM_INTERVAL_SECONDS if payload.queue_lane == "all" else _LANE_IDLE_SECONDS
            paced_until = db.info.pop(SCAN_CLAIM_WAIT_KEY, None)
            if paced_until is not None:
                idle_seconds = max(_MIN_CLAIM_INTERVAL_SECONDS, ceil((paced_until - _now()).total_seconds()))
            if result is None:
                _defer_claims(
                    payload.workspace_id,
                    seconds=idle_seconds,
                    queue_lane=payload.queue_lane,
                )
            return {
                "job": result,
                "retry_after_seconds": (
                    int(idle_seconds) if result is None else 0
                ),
                **({"throttled": True} if paced_until is not None else {}),
            }
    finally:
        _release_claim_execution(payload.workspace_id)


@router.post("/photo-claim")
def claim_photo(
    payload: FastAgentIdentity,
    db: Session = Depends(get_unscoped_db),
) -> dict:
    try:
        _validate_workspace_merchant(
            db,
            workspace_id=payload.workspace_id,
            merchant_uid=payload.merchant_uid,
        )
        _touch_agent(payload, role="photo")
        with workspace_context(payload.workspace_id):
            job = _claim_photo_job(
                db,
                agent_id=payload.agent_id,
            )
            db.commit()
    except ValueError as exc:
        db.rollback()
        raise _conflict(exc) from exc
    return {
        "job": job,
        "retry_after_seconds": 60 if job is None else 0,
    }


@router.post("/photo-jobs/{product_id}/complete")
def complete_photo(
    product_id: int,
    payload: FastPhotoComplete,
    db: Session = Depends(get_unscoped_db),
) -> dict:
    try:
        with workspace_context(payload.workspace_id):
            product = db.scalar(
                select(Product)
                .where(
                    Product.id == product_id,
                )
                .with_for_update()
            )
            if product is None:
                raise ValueError("Товар фото-задания не найден")
            if product.image_backfill_lease_token != payload.lease_token:
                raise ValueError("Lease фото-задания устарел")
            if product.image_backfill_agent_id != payload.agent_id:
                raise ValueError("Фото-задание принадлежит другому Agent")

            if payload.status == "succeeded":
                image_url = normalize_product_image_url(payload.image_url)
                if not image_url:
                    raise ValueError("Agent вернул недопустимый URL фотографии")
                updated_products = _apply_shared_image(
                    db,
                    master_product_id=_master_kaspi_product_id(
                        product.kaspi_product_id
                    ),
                    image_url=image_url,
                )
                result = {
                    "status": "saved",
                    "image_url": image_url,
                    "updated_products": updated_products,
                }
            else:
                attempts_remaining = max(
                    0,
                    _PHOTO_MAX_ATTEMPTS - int(product.image_backfill_attempts or 0),
                )
                product.image_backfill_after = (
                    _now() + timedelta(seconds=payload.retry_after_seconds)
                    if attempts_remaining > 0
                    else None
                )
                product.image_backfill_error = (
                    payload.error_message or payload.error_code or "photo_failed"
                )[:1000]
                result = {
                    "status": "deferred" if attempts_remaining else "stopped",
                    "retry_after_seconds": (
                        payload.retry_after_seconds if attempts_remaining else None
                    ),
                    "attempts_remaining": attempts_remaining,
                }
            product.image_backfill_lease_token = None
            product.image_backfill_agent_id = None
            db.commit()
            return result
    except ValueError as exc:
        db.rollback()
        raise _conflict(exc) from exc


@router.post("/jobs/{job_id}/scan-complete")
def scan_complete(
    job_id: int,
    payload: FastScanComplete,
    db: Session = Depends(get_unscoped_db),
) -> dict:
    try:
        with workspace_context(payload.workspace_id), fast_unit_of_work(db, payload.workspace_id), trace_fast_operation(
            "scan_complete", payload.workspace_id, job_id=job_id,
        ) as trace:
            result = complete_scan(
                db,
                workspace_id=payload.workspace_id,
                job_id=job_id,
                agent_id=payload.agent_id,
                lease_token=payload.lease_token,
                succeeded=payload.status == "succeeded",
                market_payload=payload.market,
                error_code=payload.error_code,
                error_message=payload.error_message,
            )
            result = defer_backlogged_scan_write(db, workspace_id=payload.workspace_id,
                job_id=job_id, result=result)
            db.commit()
            trace.outcome = str(result.get("status") or "completed")[:64]
            return result
    except ValueError as exc:
        db.rollback()
        raise _conflict(exc) from exc


@router.post("/jobs/{job_id}/prepare-apply")
def prepare_job_apply(
    job_id: int,
    payload: FastPrepareApply,
    db: Session = Depends(get_unscoped_db),
) -> dict:
    try:
        with workspace_context(payload.workspace_id), fast_unit_of_work(db, payload.workspace_id), trace_fast_operation(
            "prepare_apply", payload.workspace_id, job_id=job_id,
        ) as trace:
            result = prepare_apply(
                db,
                workspace_id=payload.workspace_id,
                job_id=job_id,
                agent_id=payload.agent_id,
                lease_token=payload.lease_token,
            )
            if result.get("ready"):
                from .fast_dumping_models import FastDumpingJob, FastDumpingState
                from .preorder_modes import preorder_item
                job = db.get(FastDumpingJob, job_id)
                product = db.get(Product, job.product_id)
                if preorder_item(db, product) is not None:
                    result["respect_removed_offer"] = True
                    if not payload.respects_removed_offer:
                        from .fast_dumping_offer_runtime import _stale_offer_job
                        state = db.scalar(select(FastDumpingState).where(
                            FastDumpingState.workspace_id == payload.workspace_id,
                            FastDumpingState.product_id == job.product_id).with_for_update())
                        result = _stale_offer_job(state=state, job=job,
                            reason="Обновите Fast Agent до 1.2.11 для защиты предзаказа от восстановления снятой продажи.")
                        state.next_scan_at = datetime.now(UTC) + timedelta(minutes=5)
            db.commit()
            trace.outcome = "ready" if result.get("ready") else str(result.get("status") or "skipped")
            return result
    except ValueError as exc:
        db.rollback()
        raise _conflict(exc) from exc


@router.post("/jobs/{job_id}/apply-complete")
def apply_complete(
    job_id: int,
    payload: FastApplyComplete,
    db: Session = Depends(get_unscoped_db),
) -> dict:
    try:
        with workspace_context(payload.workspace_id), fast_unit_of_work(db, payload.workspace_id), trace_fast_operation(
            "apply_complete", payload.workspace_id, job_id=job_id,
        ) as trace:
            trace.client_ms = round(payload.latency_seconds * 1000, 1)
            result = complete_apply(
                db,
                workspace_id=payload.workspace_id,
                job_id=job_id,
                agent_id=payload.agent_id,
                lease_token=payload.lease_token,
                write_payload=payload.model_dump(
                    exclude={"agent_id", "workspace_id", "lease_token"}
                ),
            )
            db.commit()
            trace.outcome = str(result.get("status") or "completed")[:64]
            return result
    except ValueError as exc:
        db.rollback()
        raise _conflict(exc) from exc


@router.post("/jobs/{job_id}/verify-complete")
def verify_complete(
    job_id: int,
    payload: FastVerifyComplete,
    db: Session = Depends(get_unscoped_db),
) -> dict:
    try:
        with workspace_context(payload.workspace_id), fast_unit_of_work(db, payload.workspace_id), trace_fast_operation(
            "verify_complete", payload.workspace_id, job_id=job_id,
        ) as trace:
            result = complete_verification(
                db,
                workspace_id=payload.workspace_id,
                job_id=job_id,
                agent_id=payload.agent_id,
                lease_token=payload.lease_token,
                observed_own_price_kzt=payload.observed_own_price_kzt,
                verification_succeeded=payload.status == "succeeded",
                error_code=payload.error_code,
                error_message=payload.error_message,
            )
            db.commit()
            trace.outcome = str(result.get("status") or "completed")[:64]
            return result
    except ValueError as exc:
        db.rollback()
        raise _conflict(exc) from exc
