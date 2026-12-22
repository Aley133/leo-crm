from __future__ import annotations

import asyncio
import os
import re
from time import monotonic
from datetime import UTC, datetime
from typing import Any

from .kaspi_active_order_reconciliation import reconcile_active_orders
from .kaspi_product_enrichment_jobs import (
    create_job as create_enrichment_job,
    public_job as public_enrichment_job,
    run_job as run_enrichment_job,
)
from .kaspi_raw_receiver_jobs import (
    JOBS as RAW_JOBS,
    create_job as create_raw_job,
    run_job as run_raw_job,
)
from .db import SessionLocal
from .workspace_context import workspace_context
from .workspace_kaspi import (
    WorkspaceKaspiConnection,
    list_workspace_kaspi_connections,
)


POLL_INTERVAL_SECONDS = 60
STARTUP_DELAY_SECONDS = 30
FAST_LOOKBACK_MINUTES = 20
CATCHUP_LOOKBACK_MINUTES = 24 * 60
CATCHUP_INTERVAL_SECONDS = 15 * 60
CATCHUP_ACCOUNT_TIMEOUT_SECONDS = 90
FAST_ACCOUNT_TIMEOUT_SECONDS = 90
ENRICHMENT_LOOKBACK_DAYS = 31
ENRICHMENT_STARTUP_OFFSET_SECONDS = 15
ENRICHMENT_INTERVAL_SECONDS = 5 * 60
MAINTENANCE_INTERVAL_SECONDS = 2 * 60
MAINTENANCE_STARTUP_DELAY_SECONDS = 90
MAINTENANCE_ACCOUNT_TIMEOUT_SECONDS = 60
MAINTENANCE_WORK_BUDGET_SECONDS = 30
MAINTENANCE_RECONCILIATION_BATCH_SIZE = 30
FAST_ORDER_STATES = (
    "NEW",
    "SIGN_REQUIRED",
    "PICKUP",
    "DELIVERY",
    "KASPI_DELIVERY",
)
LAST_RUN: dict[str, Any] = {
    "status": "idle",
    "cycle": 0,
    "started_at": None,
    "finished_at": None,
    "days": None,
    "mode": None,
    "lookback_minutes": None,
    "poll_interval_seconds": POLL_INTERVAL_SECONDS,
    "raw_job_id": None,
    "enrichment_job_id": None,
    "message": "Kaspi polling has not started",
}
ENRICHMENT_LAST_RUN: dict[str, Any] = {
    "status": "idle",
    "cycle": 0,
    "started_at": None,
    "finished_at": None,
    "lookback_days": ENRICHMENT_LOOKBACK_DAYS,
    "message": "Kaspi product enrichment has not started",
}
MAINTENANCE_LAST_RUN: dict[str, Any] = {
    "status": "idle",
    "cycle": 0,
    "started_at": None,
    "finished_at": None,
    "days": None,
    "mode": None,
    "message": "Kaspi order maintenance has not started",
}
_ORDER_SYNC_LOCK: asyncio.Lock | None = None
_ORDER_SYNC_LOOP: asyncio.AbstractEventLoop | None = None


def order_sync_lock() -> asyncio.Lock:
    """Serialize in-process operations that can update existing Kaspi orders."""

    global _ORDER_SYNC_LOCK, _ORDER_SYNC_LOOP
    loop = asyncio.get_running_loop()
    if _ORDER_SYNC_LOCK is None or _ORDER_SYNC_LOOP is not loop:
        _ORDER_SYNC_LOCK = asyncio.Lock()
        _ORDER_SYNC_LOOP = loop
    return _ORDER_SYNC_LOCK


def polling_enabled() -> bool:
    raw = os.getenv("KASPI_ORDER_POLL_ENABLED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def polling_interval_seconds() -> int:
    raw = os.getenv("KASPI_ORDER_POLL_INTERVAL_SECONDS", str(POLL_INTERVAL_SECONDS)).strip()
    try:
        value = int(raw)
    except ValueError:
        return POLL_INTERVAL_SECONDS
    return max(30, value)


def polling_startup_delay_seconds() -> float:
    raw = os.getenv(
        "KASPI_ORDER_POLL_STARTUP_DELAY_SECONDS",
        str(STARTUP_DELAY_SECONDS),
    ).strip()
    try:
        value = float(raw)
    except ValueError:
        return float(STARTUP_DELAY_SECONDS)
    return max(0.0, min(300.0, value))


def fast_account_timeout_seconds() -> float:
    raw = os.getenv(
        "KASPI_ORDER_FAST_ACCOUNT_TIMEOUT_SECONDS",
        str(FAST_ACCOUNT_TIMEOUT_SECONDS),
    ).strip()
    try:
        value = float(raw)
    except ValueError:
        return float(FAST_ACCOUNT_TIMEOUT_SECONDS)
    return max(30.0, min(300.0, value))


def enrichment_interval_seconds() -> float:
    raw = os.getenv(
        "KASPI_ORDER_ENRICHMENT_INTERVAL_SECONDS",
        str(ENRICHMENT_INTERVAL_SECONDS),
    ).strip()
    try:
        value = float(raw)
    except ValueError:
        return float(ENRICHMENT_INTERVAL_SECONDS)
    return max(60.0, min(3600.0, value))


def maintenance_interval_seconds() -> int:
    raw = os.getenv(
        "KASPI_ORDER_MAINTENANCE_INTERVAL_SECONDS",
        str(MAINTENANCE_INTERVAL_SECONDS),
    ).strip()
    try:
        value = int(raw)
    except ValueError:
        return MAINTENANCE_INTERVAL_SECONDS
    return max(60, value)


def maintenance_startup_delay_seconds() -> float:
    raw = os.getenv(
        "KASPI_ORDER_MAINTENANCE_STARTUP_DELAY_SECONDS",
        str(MAINTENANCE_STARTUP_DELAY_SECONDS),
    ).strip()
    try:
        value = float(raw)
    except ValueError:
        return float(MAINTENANCE_STARTUP_DELAY_SECONDS)
    return max(0.0, min(maintenance_interval_seconds(), value))


async def _wait_or_stop(stop_event: asyncio.Event, seconds: float) -> bool:
    """Return true when shutdown was requested before the timeout elapsed."""
    if seconds <= 0:
        return stop_event.is_set()
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        return True
    except TimeoutError:
        return False


def _workspace_connections() -> list[WorkspaceKaspiConnection]:
    """Load configured accounts without blocking the asyncio event loop."""

    with SessionLocal() as session:
        return list_workspace_kaspi_connections(session)


def _raw_error_categories(errors):
    categories = set()
    for error in errors:
        kind = str(error.get("kind") or "unknown")
        # Publish a status category only, never request URLs or credentials.
        match = re.search(r"(?:error|status)[^0-9]{0,12}([45][0-9]{2})", str(error.get("error") or ""), re.I)
        categories.add("http_" + match.group(1) if match else kind)
    return sorted(categories)


async def _run_account_cycle(
    connection: WorkspaceKaspiConnection,
    *,
    days: int,
    mode: str,
    lookback_minutes: int | None,
    enrich_products: bool,
) -> dict[str, Any]:
    catchup = mode == "fast" and (lookback_minutes or 0) > FAST_LOOKBACK_MINUTES
    with workspace_context(connection.workspace_id):
        raw_job_id = create_raw_job(
            days=days,
            timezone_name=connection.timezone,
            marketplace_account_id=connection.account_id,
            workspace_id=connection.workspace_id,
            lookback_minutes=lookback_minutes,
            states=FAST_ORDER_STATES if mode == "fast" and not catchup else None,
            missing_orders_only=catchup,
        )
        await run_raw_job(
            raw_job_id,
            api_token=connection.api_token,
            marketplace_account_id=connection.account_id,
        )
        raw_job = RAW_JOBS.get(raw_job_id) or {}
        if raw_job.get("status") == "failed":
            return {
                "workspace_id": connection.workspace_id,
                "account_id": connection.account_id,
                "status": "failed",
                "raw_job_id": raw_job_id,
                "message": str(raw_job.get("message") or "Kaspi raw import failed"),
            }

        enrichment_job_id = None
        enrichment: dict[str, Any] = {}
        if enrich_products:
            enrichment_job_id = create_enrichment_job(
                days=days,
                marketplace_account_id=connection.account_id,
                workspace_id=connection.workspace_id,
                lookback_minutes=lookback_minutes if mode == "fast" else None,
            )
            await run_enrichment_job(
                enrichment_job_id,
                api_token=connection.api_token,
                marketplace_account_id=connection.account_id,
            )
            enrichment = public_enrichment_job(enrichment_job_id) or {}
        active_reconciliation = None
        if mode != "fast":
            active_reconciliation = await reconcile_active_orders(connection)
        raw_errors = list(raw_job.get("errors") or [])
        enrichment_errors = list(enrichment.get("errors") or [])
        reconciliation_errors = (
            list(active_reconciliation.errors)
            if active_reconciliation is not None
            else []
        )
        has_errors = bool(raw_errors or enrichment_errors or reconciliation_errors)
        return {
            "workspace_id": connection.workspace_id,
            "account_id": connection.account_id,
            "mode": mode,
            "status": "completed_with_errors" if has_errors else "completed",
            "raw_job_id": raw_job_id,
            "enrichment_job_id": enrichment_job_id,
            "orders": raw_job.get("orders_count", 0),
            "imported": raw_job.get("imported_count", 0),
            "updated": raw_job.get("updated_count", 0),
            "product_lines": enrichment.get("updated", 0),
            "linked": enrichment.get("linked", 0),
            "allocated": enrichment.get("allocated", 0),
            "active_orders_checked": (
                active_reconciliation.checked
                if active_reconciliation is not None
                else 0
            ),
            "active_orders_found": (
                active_reconciliation.found
                if active_reconciliation is not None
                else 0
            ),
            "active_orders_updated": (
                active_reconciliation.updated
                if active_reconciliation is not None
                else 0
            ),
            "active_orders_missing": (
                active_reconciliation.missing
                if active_reconciliation is not None
                else 0
            ),
            "error_categories": _raw_error_categories(raw_errors),
            "errors": (
                len(raw_errors)
                + len(enrichment_errors)
                + len(reconciliation_errors)
            ),
        }


async def run_poll_cycle(
    *,
    days: int,
    mode: str = "full",
    lookback_minutes: int | None = None,
    enrich_products: bool = True,
    status_store: dict[str, Any] | None = None,
) -> None:
    status = LAST_RUN if status_store is None else status_store
    status.update(
        {
            "status": "running",
            "started_at": datetime.now(UTC).isoformat(),
            "finished_at": None,
            "days": days,
            "mode": mode,
            "lookback_minutes": lookback_minutes,
            "poll_interval_seconds": polling_interval_seconds(),
            "accounts": [],
            "message": (
                f"Kaspi order polling started: mode={mode}, "
                f"lookback={lookback_minutes or days * 24 * 60} minute(s)"
            ),
        }
    )

    connections = await asyncio.to_thread(_workspace_connections)
    if not connections:
        status.update(
            {
                "status": "not_configured",
                "finished_at": datetime.now(UTC).isoformat(),
                "message": "No active Kaspi accounts are configured",
                "accounts": [],
            }
        )
        return

    results: list[dict[str, Any]] = []
    for connection in connections:
        try:
            operation = _run_account_cycle(
                connection,
                days=days,
                mode=mode,
                lookback_minutes=lookback_minutes,
                enrich_products=enrich_products,
            )
            if mode == "fast":
                result = await asyncio.wait_for(
                    operation,
                    timeout=(CATCHUP_ACCOUNT_TIMEOUT_SECONDS
                        if (lookback_minutes or 0) > FAST_LOOKBACK_MINUTES
                        else fast_account_timeout_seconds()),
                )
            else:
                result = await operation
            results.append(result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # One marketplace account must never starve the accounts that
            # follow it in the polling cycle. Keep processing and retain an
            # account-scoped diagnostic in the aggregate health snapshot.
            results.append(
                {
                    "workspace_id": connection.workspace_id,
                    "account_id": connection.account_id,
                    "mode": mode,
                    "status": "failed",
                    "errors": 1,
                    "message": ("Kaspi account request timed out" if isinstance(exc, TimeoutError)
                        else f"{type(exc).__name__}: {str(exc)[:500]}"),
                }
            )
    has_failures = any(item["status"] == "failed" for item in results)
    has_errors = any(item["status"] == "completed_with_errors" for item in results)
    totals = {
        key: sum(int(item.get(key) or 0) for item in results)
        for key in (
            "orders",
            "imported",
            "updated",
            "product_lines",
            "linked",
            "allocated",
            "active_orders_checked",
            "active_orders_found",
            "active_orders_updated",
            "active_orders_missing",
            "errors",
        )
    }
    status.update(
        {
            "status": (
                "failed"
                if has_failures
                else "completed_with_errors"
                if has_errors
                else "completed"
            ),
            "finished_at": datetime.now(UTC).isoformat(),
            "accounts": results,
            "message": (
                f"Kaspi polling {mode} completed for {len(results)} account(s): "
                f"orders={totals['orders']}, imported={totals['imported']}, "
                f"updated={totals['updated']}, product_lines={totals['product_lines']}, "
                f"linked={totals['linked']}, allocated={totals['allocated']}, "
                f"active_checked={totals['active_orders_checked']}, "
                f"active_updated={totals['active_orders_updated']}, "
                f"errors={totals['errors']}"
            ),
        }
    )


async def _run_missing_order_catchup(status: dict[str, Any]) -> None:
    try:
        await run_poll_cycle(
            days=1, mode="fast", lookback_minutes=CATCHUP_LOOKBACK_MINUTES,
            enrich_products=False, status_store=status,
        )
    except asyncio.CancelledError:
        status.update(status="cancelled", finished_at=datetime.now(UTC).isoformat())
        raise
    except Exception as exc:
        status.update(
            status="failed",
            finished_at=datetime.now(UTC).isoformat(),
            message=f"Kaspi catchup failed: {type(exc).__name__}",
        )


async def polling_loop(stop_event: asyncio.Event) -> None:
    if not polling_enabled():
        LAST_RUN["message"] = "Kaspi polling is disabled"
        return

    startup_delay = polling_startup_delay_seconds()
    if startup_delay:
        LAST_RUN["message"] = (
            f"Kaspi polling will start after {startup_delay:g} second startup grace period"
        )
        if await _wait_or_stop(stop_event, startup_delay):
            return

    cycle = 0
    last_catchup_attempt = None
    catchup_status: dict[str, Any] = {}
    catchup_task: asyncio.Task[None] | None = None
    try:
        while not stop_event.is_set():
            cycle_started = monotonic()
            cycle += 1
            LAST_RUN["cycle"] = cycle
            try:
                async with order_sync_lock():
                    await run_poll_cycle(
                        days=1, mode="fast", lookback_minutes=FAST_LOOKBACK_MINUTES,
                        enrich_products=False,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LAST_RUN.update(
                    status="failed",
                    finished_at=datetime.now(UTC).isoformat(),
                    message=f"Kaspi polling failed: {type(exc).__name__}: {exc}",
                )

            catchup_due = (
                last_catchup_attempt is None
                or monotonic() - last_catchup_attempt >= CATCHUP_INTERVAL_SECONDS
            )
            if (
                not stop_event.is_set()
                and catchup_due
                and LAST_RUN.get("status") == "completed"
                and (catchup_task is None or catchup_task.done())
            ):
                last_catchup_attempt = monotonic()
                LAST_RUN["catchup"] = catchup_status
                catchup_task = asyncio.create_task(_run_missing_order_catchup(catchup_status))

            LAST_RUN["cycle_elapsed_seconds"] = round(monotonic() - cycle_started, 3)
            # Fixed delay avoids immediately repeating slow or timed-out cycles.
            await _wait_or_stop(stop_event, polling_interval_seconds())
    finally:
        if catchup_task is not None and not catchup_task.done():
            catchup_task.cancel()
            await asyncio.gather(catchup_task, return_exceptions=True)


async def run_enrichment_cycle() -> None:
    """Run one bounded unresolved-product repair pass for every account."""

    ENRICHMENT_LAST_RUN.update(
        {
            "status": "running",
            "started_at": datetime.now(UTC).isoformat(),
            "finished_at": None,
            "lookback_days": ENRICHMENT_LOOKBACK_DAYS,
            "message": "Kaspi product enrichment started",
        }
    )
    connections = await asyncio.to_thread(_workspace_connections)
    results: list[dict[str, Any]] = []
    for connection in connections:
        try:
            with workspace_context(connection.workspace_id):
                job_id = create_enrichment_job(
                    days=ENRICHMENT_LOOKBACK_DAYS,
                    marketplace_account_id=connection.account_id,
                    workspace_id=connection.workspace_id,
                )
                await asyncio.wait_for(
                    run_enrichment_job(
                        job_id,
                        api_token=connection.api_token,
                        marketplace_account_id=connection.account_id,
                    ),
                    timeout=120,
                )
                result = public_enrichment_job(job_id) or {}
            results.append(
                {
                    "workspace_id": connection.workspace_id,
                    "account_id": connection.account_id,
                    "status": result.get("status", "unknown"),
                    "total": result.get("total", 0),
                    "processed": result.get("processed", 0),
                    "updated": result.get("updated", 0),
                    "linked": result.get("linked", 0),
                    "allocated": result.get("allocated", 0),
                    "request_count": result.get("request_count", 0),
                    "errors": len(result.get("errors") or []),
                }
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            results.append(
                {
                    "workspace_id": connection.workspace_id,
                    "account_id": connection.account_id,
                    "status": "failed",
                    "errors": 1,
                    "message": ("Kaspi account request timed out" if isinstance(exc, TimeoutError)
                        else f"{type(exc).__name__}: {str(exc)[:500]}"),
                }
            )
    error_count = sum(int(item["errors"]) for item in results)
    ENRICHMENT_LAST_RUN.update(
        {
            "status": "completed_with_errors" if error_count else "completed",
            "finished_at": datetime.now(UTC).isoformat(),
            "accounts": results,
            "message": (
                f"Kaspi product enrichment completed for {len(results)} account(s): "
                f"linked={sum(int(item.get('linked') or 0) for item in results)}, "
                f"errors={error_count}"
            ),
        }
    )


async def enrichment_polling_loop(stop_event: asyncio.Event) -> None:
    """Enrich unresolved lines without overlapping another order sync."""

    if not polling_enabled():
        ENRICHMENT_LAST_RUN["message"] = "Kaspi product enrichment is disabled"
        return
    startup_delay = polling_startup_delay_seconds() + ENRICHMENT_STARTUP_OFFSET_SECONDS
    if await _wait_or_stop(stop_event, startup_delay):
        return

    cycle = 0
    while not stop_event.is_set():
        cycle_started = monotonic()
        cycle += 1
        ENRICHMENT_LAST_RUN["cycle"] = cycle
        try:
            async with order_sync_lock():
                await run_enrichment_cycle()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            ENRICHMENT_LAST_RUN.update(
                {
                    "status": "failed",
                    "finished_at": datetime.now(UTC).isoformat(),
                    "message": f"Kaspi product enrichment failed: {type(exc).__name__}: {exc}",
                }
            )
        ENRICHMENT_LAST_RUN["cycle_elapsed_seconds"] = round(
            monotonic() - cycle_started,
            3,
        )
        await _wait_or_stop(stop_event, enrichment_interval_seconds())


async def run_maintenance_cycle() -> None:
    """Repair a small slice of active orders without a second full raw import."""

    MAINTENANCE_LAST_RUN.update(
        {
            "status": "running",
            "started_at": datetime.now(UTC).isoformat(),
            "finished_at": None,
            "mode": "active_reconciliation",
            "message": "Kaspi active-order reconciliation started",
        }
    )
    connections = await asyncio.to_thread(_workspace_connections)
    results: list[dict[str, Any]] = []
    for connection in connections:
        try:
            with workspace_context(connection.workspace_id):
                result = await asyncio.wait_for(
                    reconcile_active_orders(
                        connection,
                        batch_size=MAINTENANCE_RECONCILIATION_BATCH_SIZE,
                        time_budget_seconds=MAINTENANCE_WORK_BUDGET_SECONDS,
                    ),
                    timeout=MAINTENANCE_ACCOUNT_TIMEOUT_SECONDS,
                )
            results.append(
                {
                    "workspace_id": connection.workspace_id,
                    "account_id": connection.account_id,
                    "status": "completed_with_errors" if result.errors else "completed",
                    "checked": result.checked,
                    "found": result.found,
                    "imported": result.imported,
                    "updated": result.updated,
                    "missing": result.missing,
                    "errors": len(result.errors),
                }
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            results.append(
                {
                    "workspace_id": connection.workspace_id,
                    "account_id": connection.account_id,
                    "status": "failed",
                    "errors": 1,
                    "message": ("Kaspi account request timed out" if isinstance(exc, TimeoutError)
                        else f"{type(exc).__name__}: {str(exc)[:500]}"),
                }
            )
    error_count = sum(int(item["errors"]) for item in results)
    MAINTENANCE_LAST_RUN.update(
        {
            "status": "completed_with_errors" if error_count else "completed",
            "finished_at": datetime.now(UTC).isoformat(),
            "accounts": results,
            "message": (
                f"Kaspi active-order reconciliation completed for {len(results)} account(s): "
                f"checked={sum(int(item.get('checked') or 0) for item in results)}, "
                f"updated={sum(int(item.get('updated') or 0) for item in results)}, "
                f"errors={error_count}"
            ),
        }
    )


async def maintenance_polling_loop(stop_event: asyncio.Event) -> None:
    """Run bounded lifecycle repair without overlapping minute intake."""

    if not polling_enabled():
        MAINTENANCE_LAST_RUN["message"] = "Kaspi order maintenance is disabled"
        return
    startup_delay = maintenance_startup_delay_seconds()
    MAINTENANCE_LAST_RUN["message"] = (
        f"Kaspi order maintenance will start after {startup_delay:g} seconds"
    )
    if await _wait_or_stop(stop_event, startup_delay):
        return

    cycle = 0
    while not stop_event.is_set():
        cycle_started = monotonic()
        cycle += 1
        MAINTENANCE_LAST_RUN["cycle"] = cycle
        try:
            async with order_sync_lock():
                await run_maintenance_cycle()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            MAINTENANCE_LAST_RUN.update(
                {
                    "status": "failed",
                    "finished_at": datetime.now(UTC).isoformat(),
                    "message": f"Kaspi order maintenance failed: {type(exc).__name__}: {exc}",
                }
            )
        MAINTENANCE_LAST_RUN["cycle_elapsed_seconds"] = round(
            monotonic() - cycle_started,
            3,
        )
        await _wait_or_stop(stop_event, maintenance_interval_seconds())
