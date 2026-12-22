from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import SessionLocal
from .inventory_service import allocate_order_line_fifo
from .kaspi_http_transport import KaspiHttpSettings
from .kaspi_integration import ensure_kaspi_marketplace_account
from .kaspi_order_board import courier_transmission_at
from .kaspi_order_payload import (
    canonicalize_kaspi_order_payload,
    canonicalize_kaspi_product_id,
)
from .marketplace_import import import_kaspi_order
from .models import MarketplaceAccount, MarketplaceOrder, MarketplaceRawPayload
from .product_identity_service import ensure_marketplace_listing_for_order_line
from .workspace_context import current_workspace_id


KASPI_STATES: tuple[str, ...] = (
    "NEW",
    "SIGN_REQUIRED",
    "PICKUP",
    "DELIVERY",
    "KASPI_DELIVERY",
    "ARCHIVE",
)

# Kaspi occasionally exposes a newly created order before it appears in one of
# the documented state-filtered collections. Every manual rebuild therefore
# performs one additional unfiltered request per time slice and merges it with
# the state matrix. The state-filtered requests remain the compatibility path.
_ALL_STATES = "__ALL__"
JOBS: dict[str, dict[str, Any]] = {}
JOB_HISTORY_LIMIT = 32
ORDER_PERSIST_BATCH_SIZE = 5


def _prune_job_registry() -> None:
    terminal_ids = [
        job_id
        for job_id, job in JOBS.items()
        if job.get("status") not in {"queued", "running", "saving_orders", "enriching_products"}
    ]
    while len(JOBS) >= JOB_HISTORY_LIMIT and terminal_ids:
        JOBS.pop(terminal_ids.pop(0), None)


def create_job(
    *,
    days: int,
    timezone_name: str = "Asia/Almaty",
    marketplace_account_id: int | None = None,
    workspace_id: int | None = None,
    lookback_minutes: int | None = None,
    states: tuple[str, ...] | None = None,
    missing_orders_only: bool = False,
) -> str:
    if missing_orders_only and marketplace_account_id is None:
        raise ValueError("catchup requires a marketplace account")
    if days < 1 or days > 31:
        raise ValueError("days must be between 1 and 31")
    if lookback_minutes is not None and not 1 <= lookback_minutes <= 24 * 60:
        raise ValueError("lookback_minutes must be between 1 and 1440")
    selected_states = tuple(dict.fromkeys(states or KASPI_STATES))
    if not selected_states or any(state not in KASPI_STATES for state in selected_states):
        raise ValueError("states must contain supported Kaspi order states")
    _prune_job_registry()
    job_id = uuid.uuid4().hex
    now = datetime.now(UTC)
    start = (
        now - timedelta(minutes=lookback_minutes)
        if lookback_minutes is not None
        else now - timedelta(days=days)
    )
    range_count = days if lookback_minutes is None else 1
    ranges_per_day = len(selected_states) + 1
    JOBS[job_id] = {
        "id": job_id,
        "workspace_id": current_workspace_id() if workspace_id is None else int(workspace_id),
        "marketplace_account_id": marketplace_account_id,
        "status": "queued",
        "days": days,
        "lookback_minutes": lookback_minutes,
        "states": selected_states,
        "missing_orders_only": missing_orders_only,
        "timezone": timezone_name,
        "from_ms": int(start.timestamp() * 1000),
        "to_ms": int(now.timestamp() * 1000),
        "started_at": None,
        "finished_at": None,
        "progress": {"completed": 0, "total": range_count * ranges_per_day, "percent": 0},
        "request_count": 0,
        "orders_count": 0,
        "orders_ready": False,
        "imported_count": 0,
        "updated_count": 0,
        "latest_order_at": None,
        "state_counts": {},
        "errors": [],
        "message": "Задание поставлено в очередь",
    }
    return job_id


def public_job(job_id: str) -> dict[str, Any] | None:
    job = JOBS.get(job_id)
    if job is None or int(job.get("workspace_id") or 1) != current_workspace_id():
        return None
    return dict(job)


def _attrs(item: dict[str, Any]) -> dict[str, Any]:
    value = item.get("attributes")
    return value if isinstance(value, dict) else {}


def _items(body: Any) -> list[dict[str, Any]]:
    if not isinstance(body, dict):
        return []
    data = body.get("data")
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _meta(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        return {}
    value = body.get("meta")
    return value if isinstance(value, dict) else {}


def _included_index(body: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    included = body.get("included")
    if not isinstance(included, list):
        return {}
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for item in included:
        if not isinstance(item, dict):
            continue
        key = (str(item.get("type") or ""), str(item.get("id") or ""))
        if all(key):
            result[key] = item
    return result


def _flatten_entry(
    entry: dict[str, Any],
    included: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    result = dict(entry)
    attrs = dict(entry.get("attributes") or {})
    relationships = entry.get("relationships") if isinstance(entry.get("relationships"), dict) else {}
    title_candidates = [attrs.get("name"), attrs.get("title")]
    sku_candidates = [attrs.get("offerCode"), attrs.get("merchantSku"), attrs.get("sku")]
    external_product_id = attrs.get("productId") or attrs.get("externalProductId")

    for relation_name in ("merchantProduct", "product", "masterProduct"):
        relation = relationships.get(relation_name)
        ref = relation.get("data") if isinstance(relation, dict) else None
        if not isinstance(ref, dict):
            continue
        ref_type = str(ref.get("type") or "")
        ref_id = str(ref.get("id") or "")
        external_product_id = external_product_id or ref_id or None
        resource = included.get((ref_type, ref_id), {})
        resource_attrs = resource.get("attributes") if isinstance(resource, dict) else None
        if isinstance(resource_attrs, dict):
            title_candidates.extend([resource_attrs.get("name"), resource_attrs.get("title")])
            sku_candidates.extend(
                [resource_attrs.get("code"), resource_attrs.get("sku"), resource_attrs.get("offerCode")]
            )

    attrs["name"] = next(
        (str(value).strip() for value in title_candidates if value not in (None, "") and str(value).strip()),
        "Unknown product",
    )
    sku = next(
        (str(value).strip() for value in sku_candidates if value not in (None, "") and str(value).strip()),
        None,
    )
    if sku is not None:
        attrs["offerCode"] = sku
    if external_product_id is not None:
        attrs["productId"] = canonicalize_kaspi_product_id(external_product_id)
    result["attributes"] = attrs
    return result


def _entries_from_relationship(
    order: dict[str, Any],
    included: dict[tuple[str, str], dict[str, Any]],
) -> list[dict[str, Any]]:
    relationships = order.get("relationships") if isinstance(order.get("relationships"), dict) else {}
    relation = relationships.get("entries")
    refs = relation.get("data") if isinstance(relation, dict) else None
    if not isinstance(refs, list):
        return []
    entries: list[dict[str, Any]] = []
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        resource = included.get((str(ref.get("type") or ""), str(ref.get("id") or "")))
        if resource is not None:
            entries.append(_flatten_entry(resource, included))
    return entries


async def _fetch_entries(
    client: httpx.AsyncClient,
    *,
    order_id: str,
    headers: dict[str, str],
) -> list[dict[str, Any]]:
    response = await client.get(
        f"/orders/{order_id}/entries",
        params={"page[size]": 200, "include": "product,merchantProduct,masterProduct"},
        headers=headers,
    )
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict):
        return []
    included = _included_index(body)
    return [_flatten_entry(entry, included) for entry in _items(body)]


async def _hydrate_page(
    client: httpx.AsyncClient,
    body: dict[str, Any],
    *,
    headers: dict[str, str],
    fetch_missing_entries: bool = True,
) -> list[dict[str, Any]]:
    included = _included_index(body)
    hydrated: list[dict[str, Any]] = []
    for order in _items(body):
        resource = dict(order)
        attrs = dict(order.get("attributes") or {})
        entries = _entries_from_relationship(order, included)
        order_id = str(order.get("id") or "").strip()
        if not entries and order_id and fetch_missing_entries:
            try:
                entries = await _fetch_entries(client, order_id=order_id, headers=headers)
            except (httpx.HTTPError, ValueError):
                # Preserve existing CRM lines by omitting the field when Kaspi's
                # secondary entries endpoint is temporarily unavailable.
                entries = []
        if entries:
            attrs["entries"] = entries
        else:
            attrs.pop("entries", None)
        resource["attributes"] = attrs
        hydrated.append(resource)
    return hydrated


def _delivery_cost(payload: dict[str, Any]) -> float:
    try:
        return float(_attrs(payload).get("deliveryCostForSeller") or 0)
    except (TypeError, ValueError):
        return 0.0


def _history_record(
    session,
    *,
    marketplace_account_id: int,
    external_order_id: str,
) -> dict[str, Any] | None:
    delivery_cost = MarketplaceRawPayload.payload_json["attributes"][
        "deliveryCostForSeller"
    ].as_float()
    rows = session.execute(
        select(delivery_cost, MarketplaceRawPayload.received_at)
        .where(
            MarketplaceRawPayload.marketplace_account_id == marketplace_account_id,
            MarketplaceRawPayload.payload_type == "order",
            MarketplaceRawPayload.external_object_id == external_order_id,
        )
        .order_by(MarketplaceRawPayload.received_at.asc(), MarketplaceRawPayload.id.asc())
        .execution_options(yield_per=50)
    )
    previous_cost = 0.0
    try:
        for raw_cost, received_at in rows:
            try:
                current_cost = float(raw_cost or 0)
            except (TypeError, ValueError):
                current_cost = 0.0
            if current_cost > 0 and previous_cost <= 0:
                return {
                    "transfer_started_at": received_at.isoformat(),
                    "transfer_started_source": "delivery_cost_transition",
                }
            previous_cost = current_cost
    finally:
        rows.close()
    return None


def _order_external_id(payload: dict[str, Any]) -> str:
    return str(payload.get("id") or _attrs(payload).get("code") or "").strip()


def _known_order_ids(
    session: Session,
    orders: list[dict[str, Any]],
    account_id: int,
) -> set[str]:
    external_ids = {_order_external_id(order) for order in orders} - {""}
    if not external_ids:
        return set()
    return set(session.scalars(select(MarketplaceOrder.external_order_id).where(
        MarketplaceOrder.marketplace_account_id == account_id,
        MarketplaceOrder.external_order_id.in_(external_ids),
    )))


def _missing_orders(
    orders: list[dict[str, Any]],
    account_id: int,
) -> list[dict[str, Any]]:
    with SessionLocal() as session:
        known_ids = _known_order_ids(session, orders, account_id)
    return [order for order in orders if _order_external_id(order) not in known_ids]


def _persist_orders(
    orders: list[dict[str, Any]],
    *,
    timezone_name: str,
    marketplace_account_id: int | None = None,
    missing_orders_only: bool = False,
) -> tuple[int, int]:
    imported = 0
    updated = 0
    observed_at = datetime.now(UTC)
    with SessionLocal() as session:
        with session.begin():
            products_to_sync: set[int] = set()
            account = (
                session.scalar(
                    select(MarketplaceAccount)
                    .where(MarketplaceAccount.id == marketplace_account_id)
                    .with_for_update()
                )
                if marketplace_account_id is not None
                else ensure_kaspi_marketplace_account(session)
            )
            if account is None:
                raise RuntimeError("Kaspi marketplace account is missing")
            # Catchup fetches independently of the minute poll. Recheck under
            # the account lock so an older snapshot cannot change an order
            # imported by the minute poll or reconciliation while we fetched.
            known_ids = _known_order_ids(session, orders, account.id) if missing_orders_only else set()
            for source_payload in orders:
                external_order_id = _order_external_id(source_payload)
                if not external_order_id or external_order_id in known_ids:
                    continue
                source_attributes = _attrs(source_payload)
                needs_delivery_history = (
                    _delivery_cost(source_payload) > 0
                    and courier_transmission_at(source_attributes, observed_at=observed_at) is None
                    and not source_attributes.get("courierTransmissionPlanningDate")
                )
                history = (
                    _history_record(
                        session,
                        marketplace_account_id=account.id,
                        external_order_id=external_order_id,
                    )
                    if needs_delivery_history
                    else None
                )
                payload = canonicalize_kaspi_order_payload(
                    source_payload,
                    now=observed_at,
                    history_record=history,
                    timezone_name=timezone_name,
                    handoff_cutoff_hour=21,
                )
                result = import_kaspi_order(
                    session,
                    marketplace_account_id=account.id,
                    payload=payload,
                    checkpoint_stream="raw_receiver_orders",
                )
                if result.created:
                    imported += 1
                    if missing_orders_only:
                        known_ids.add(external_order_id)
                elif result.changed:
                    updated += 1
                # Adding/receiving an inventory batch already reconciles every
                # existing order for that product. Re-running identity, FIFO and
                # XML work for an unchanged order made a 7-day manual refresh
                # spend minutes repeating writes after Kaspi was already read.
                if not result.created and not result.changed:
                    continue
                order = session.get(MarketplaceOrder, result.order_id)
                if order is not None:
                    for line in order.lines:
                        ensure_marketplace_listing_for_order_line(
                            session,
                            marketplace_account_id=account.id,
                            order_line=line,
                            allocate_inventory=False,
                        )
                        # Product identity can be backfilled even for an unchanged
                        # order. Allocate after identity resolution on every manual
                        # rebuild; the FIFO service is idempotent per order line.
                        allocation = allocate_order_line_fifo(
                            session,
                            order_line=line,
                            order=order,
                            allocated_at=observed_at,
                            sync_feed=False,
                        )
                        if line.product_id is not None and (
                            allocation.newly_allocated_quantity > 0
                            or (
                                allocation.remaining_quantity > 0
                                and order.status not in {"cancelling", "cancelled", "returned"}
                            )
                        ):
                            products_to_sync.add(int(line.product_id))
            if products_to_sync:
                from .dumping_service import sync_product_inventory_to_feed

                for product_id in sorted(products_to_sync):
                    sync_product_inventory_to_feed(
                        session,
                        product_id=product_id,
                        reason="order_inventory_batch_allocated",
                    )
    return imported, updated


async def _persist_orders_in_batches(
    orders: list[dict[str, Any]],
    *,
    timezone_name: str,
    marketplace_account_id: int | None = None,
    missing_orders_only: bool = False,
) -> tuple[int, int]:
    """Persist bounded transactions and yield between them.

    A full refresh previously held one PostgreSQL connection for the complete
    order set. Small idempotent batches return the connection regularly so agent
    claims and the CRM UI cannot be starved by automatic synchronization.
    """
    imported = 0
    updated = 0
    for start in range(0, len(orders), ORDER_PERSIST_BATCH_SIZE):
        batch = orders[start : start + ORDER_PERSIST_BATCH_SIZE]
        persistence_options: dict[str, Any] = {"timezone_name": timezone_name}
        if marketplace_account_id is not None:
            persistence_options["marketplace_account_id"] = marketplace_account_id
        if missing_orders_only:
            persistence_options["missing_orders_only"] = True
        persistence = asyncio.create_task(asyncio.to_thread(
            _persist_orders,
            batch,
            **persistence_options,
        ))
        try:
            batch_imported, batch_updated = await asyncio.shield(persistence)
        except asyncio.CancelledError:
            # Cancelling to_thread does not stop its transaction. Keep the
            # caller's sync lock until the worker has committed or rolled back,
            # otherwise the next cycle competes with an orphan account lock.
            await persistence
            raise
        imported += batch_imported
        updated += batch_updated
        await asyncio.sleep(0)
    return imported, updated


def _creation_ms(item: dict[str, Any]) -> int:
    value = _attrs(item).get("creationDate")
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _state_name(item: dict[str, Any]) -> str:
    return str(_attrs(item).get("state") or "UNKNOWN").strip().upper() or "UNKNOWN"


async def run_job(
    job_id: str,
    *,
    api_token: str | None = None,
    marketplace_account_id: int | None = None,
) -> None:
    job = JOBS[job_id]
    job["status"] = "running"
    job["started_at"] = datetime.now(UTC).isoformat()
    job["message"] = "Загрузка заказов из Kaspi"

    try:
        settings = (
            KaspiHttpSettings.from_environment()
            if api_token is None
            else KaspiHttpSettings.from_environment_defaults(api_token)
        )
        selected_account_id = (
            marketplace_account_id
            if marketplace_account_id is not None
            else job.get("marketplace_account_id")
        )
        missing_orders_only = bool(job.get("missing_orders_only"))
        if missing_orders_only and selected_account_id is None:
            raise ValueError("catchup requires a marketplace account")
        day_ms = 24 * 60 * 60 * 1000
        min_split_ms = 60 * 60 * 1000
        selected_states = tuple(job.get("states") or KASPI_STATES)
        base_chunks: list[tuple[str, int, int]] = []
        cursor = int(job["from_ms"])
        stop_at = int(job["to_ms"])
        ordered_states = (
            (*selected_states, _ALL_STATES) if missing_orders_only else (_ALL_STATES, *selected_states)
        )
        while cursor <= stop_at:
            if missing_orders_only and stop_at - cursor <= day_ms:
                end = stop_at
            else:
                end = min(cursor + day_ms - 1, stop_at)
            for state in ordered_states:
                base_chunks.append((state, cursor, end))
            cursor = end + 1

        unique: dict[str, dict[str, Any]] = {}
        errors: list[dict[str, Any]] = []
        completed = 0
        lock = asyncio.Lock()
        queue: asyncio.Queue[tuple[str, int, int]] = asyncio.Queue()
        for chunk in base_chunks:
            queue.put_nowait(chunk)

        headers = {
            "Accept": "application/vnd.api+json",
            "Content-Type": "application/vnd.api+json",
            "X-Auth-Token": settings.api_token,
            "User-Agent": "leo-crm-raw-receiver/1.0.2",
        }

        async with httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=httpx.Timeout(connect=10, read=15, write=10, pool=15),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=5),
        ) as client:
            async def fetch_range(state: str, start_ms: int, end_ms: int) -> None:
                page_number = 0
                page_size = 50
                while True:
                    params: dict[str, Any] = {
                        "page[number]": page_number,
                        "page[size]": page_size,
                        "sort": "-creationDate",
                        "include": "entries",
                        "filter[orders][creationDate][$ge]": start_ms,
                        "filter[orders][creationDate][$le]": end_ms,
                    }
                    if state != _ALL_STATES:
                        params["filter[orders][state]"] = state
                    try:
                        response = await asyncio.wait_for(
                            client.get("/orders", params=params, headers=headers), timeout=15
                        )
                        async with lock:
                            job["request_count"] += 1
                        response.raise_for_status()
                        body = response.json()
                        page_items = await _hydrate_page(
                            client,
                            body if isinstance(body, dict) else {},
                            headers=headers,
                            fetch_missing_entries=not missing_orders_only,
                        )
                        async with lock:
                            for item in page_items:
                                if missing_orders_only and not start_ms <= _creation_ms(item) <= end_ms:
                                    continue
                                key = _order_external_id(item)
                                if not key:
                                    continue
                                if missing_orders_only and not _attrs(item).get("entries"):
                                    inline_entries = _attrs(unique.get(key, {})).get("entries")
                                    if inline_entries:
                                        item["attributes"]["entries"] = inline_entries
                                unique[key] = item
                            job["orders_count"] = len(unique)
                            label = "ALL" if state == _ALL_STATES else state
                            job["message"] = (
                                f"Получено {len(unique)} заказов; состояние {label}; "
                                f"страница {page_number + 1}"
                            )
                        meta = _meta(body)
                        page_count = meta.get("pageCount")
                        if not page_items:
                            return
                        if isinstance(page_count, int) and page_number + 1 >= page_count:
                            return
                        if not isinstance(page_count, int) and len(page_items) < page_size:
                            return
                        page_number += 1
                    except (TimeoutError, httpx.TimeoutException, httpx.RequestError) as exc:
                        async with lock:
                            job["request_count"] += 1
                        span = end_ms - start_ms + 1
                        if page_number == 0 and span > min_split_ms and (
                            not missing_orders_only or state != _ALL_STATES
                        ):
                            middle = start_ms + span // 2
                            await fetch_range(state, start_ms, middle - 1)
                            await fetch_range(state, middle, end_ms)
                            return
                        # The unfiltered request is an additional completeness probe.
                        # A deployment whose Kaspi endpoint requires state filters
                        # still succeeds through the documented state matrix.
                        if state == _ALL_STATES:
                            return
                        async with lock:
                            errors.append(
                                {
                                    "kind": "timeout",
                                    "state": state,
                                    "from_ms": start_ms,
                                    "to_ms": end_ms,
                                    "page": page_number,
                                    "error": type(exc).__name__,
                                }
                            )
                        return
                    except (httpx.HTTPStatusError, ValueError) as exc:
                        if state == _ALL_STATES:
                            return
                        async with lock:
                            errors.append(
                                {
                                    "kind": "http_or_json_error",
                                    "state": state,
                                    "from_ms": start_ms,
                                    "to_ms": end_ms,
                                    "page": page_number,
                                    "error": str(exc)[:500],
                                }
                            )
                        return

            async def worker() -> None:
                nonlocal completed
                while True:
                    try:
                        state, start_ms, end_ms = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    try:
                        await fetch_range(state, start_ms, end_ms)
                    finally:
                        async with lock:
                            completed += 1
                            total = len(base_chunks)
                            job["progress"] = {
                                "completed": completed,
                                "total": total,
                                "percent": round(completed * 100 / total, 1) if total else 100,
                            }
                            job["errors"] = list(errors)
                        queue.task_done()

            await asyncio.gather(*(worker() for _ in range(2 if missing_orders_only else 3)))

            orders = sorted(unique.values(), key=_creation_ms, reverse=True)
            job["status"] = "saving_orders"
            job["message"] = f"Получено {len(orders)} заказов. Сохраняем их в CRM"
            if missing_orders_only:
                account_id = int(selected_account_id)
                candidates = await asyncio.to_thread(_missing_orders, orders, account_id)
                for start in range(0, len(candidates), ORDER_PERSIST_BATCH_SIZE):
                    batch = []
                    for item in candidates[start : start + ORDER_PERSIST_BATCH_SIZE]:
                        if not _attrs(item).get("entries"):
                            item, = await _hydrate_page(client, {"data": [item]}, headers=headers)
                        if not _attrs(item).get("entries"):
                            errors.append({"kind": "entries_unavailable"})
                        batch.append(item)
                    imported, _ = await _persist_orders_in_batches(
                        batch,
                        timezone_name=str(job["timezone"]),
                        marketplace_account_id=account_id,
                        missing_orders_only=True,
                    )
                    job["imported_count"] += imported

        if missing_orders_only:
            imported, updated = job["imported_count"], 0
        else:
            imported, updated = await _persist_orders_in_batches(
                orders,
                timezone_name=str(job["timezone"]),
                marketplace_account_id=(
                    None if selected_account_id is None else int(selected_account_id)
                ),
            )
        state_counts = Counter(_state_name(item) for item in orders)
        latest_ms = max((_creation_ms(item) for item in orders), default=0)
        job["orders_count"] = len(orders)
        job["imported_count"] = imported
        job["updated_count"] = updated
        job["latest_order_at"] = (
            datetime.fromtimestamp(latest_ms / 1000, tz=UTC).isoformat() if latest_ms else None
        )
        job["state_counts"] = dict(sorted(state_counts.items()))
        job["errors"] = errors
        job["status"] = "completed" if not errors else "completed_with_errors"
        freshness = f", самый свежий: {job['latest_order_at']}" if job["latest_order_at"] else ""
        job["message"] = (
            f"Готово: {len(orders)} уникальных заказов{freshness}, "
            f"ошибок отдельных диапазонов: {len(errors)}"
        )
    except asyncio.CancelledError:
        job["status"] = "failed"
        job["message"] = "Загрузка прервана до завершения"
        raise
    except Exception as exc:
        job["status"] = "failed"
        job["message"] = f"Загрузка остановлена: {type(exc).__name__}: {exc}"
        job["errors"].append({"kind": "internal", "error": repr(exc)})
    finally:
        job["finished_at"] = datetime.now(UTC).isoformat()
