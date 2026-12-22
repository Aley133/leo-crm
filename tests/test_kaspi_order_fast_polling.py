from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from backend.app import (
    kaspi_order_polling,
    kaspi_product_enrichment_jobs,
    kaspi_raw_receiver_jobs,
)
from backend.app.commerce import api as commerce_api
from backend.app.models import MarketplaceAccount, MarketplaceOrder


def test_fast_raw_job_reads_only_recent_active_order_window() -> None:
    kaspi_raw_receiver_jobs.JOBS.clear()
    job_id = kaspi_raw_receiver_jobs.create_job(
        days=1,
        lookback_minutes=kaspi_order_polling.FAST_LOOKBACK_MINUTES,
        states=kaspi_order_polling.FAST_ORDER_STATES,
    )
    job = kaspi_raw_receiver_jobs.JOBS[job_id]

    assert job["lookback_minutes"] == 20
    assert job["states"] == kaspi_order_polling.FAST_ORDER_STATES
    assert job["to_ms"] - job["from_ms"] == 20 * 60 * 1000
    assert job["progress"]["total"] == len(kaspi_order_polling.FAST_ORDER_STATES) + 1


def test_enrichment_repairs_the_full_month_backlog_in_bounded_batches() -> None:
    kaspi_product_enrichment_jobs.JOBS.clear()
    job_id = kaspi_product_enrichment_jobs.create_job(
        days=kaspi_order_polling.ENRICHMENT_LOOKBACK_DAYS,
    )

    job = kaspi_product_enrichment_jobs.JOBS[job_id]
    assert job["days"] == 31
    assert job["lookback_minutes"] is None
    assert kaspi_product_enrichment_jobs.ENRICHMENT_ORDER_LIMIT == 16


def test_fast_polling_never_runs_maintenance_inline(
    monkeypatch,
) -> None:
    calls: list[dict] = []
    stop_event = asyncio.Event()

    async def run_cycle(**options):
        calls.append(options)
        kaspi_order_polling.LAST_RUN["status"] = "completed"
        if len(calls) == 10:
            stop_event.set()

    monkeypatch.setattr(kaspi_order_polling, "polling_enabled", lambda: True)
    monkeypatch.setattr(kaspi_order_polling, "polling_startup_delay_seconds", lambda: 0)
    monkeypatch.setattr(kaspi_order_polling, "polling_interval_seconds", lambda: 0.001)
    monkeypatch.setattr(kaspi_order_polling, "run_poll_cycle", run_cycle)

    asyncio.run(kaspi_order_polling.polling_loop(stop_event))

    assert len(calls) == 10
    assert all(call["mode"] == "fast" for call in calls)
    assert calls[0]["lookback_minutes"] == 20
    assert calls[1]["lookback_minutes"] == 1440
    assert all(call["lookback_minutes"] == 20 for call in calls[2:])
    assert all(call["enrich_products"] is False for call in calls)


def test_maintenance_uses_only_bounded_active_reconciliation(monkeypatch) -> None:
    connections = [
        SimpleNamespace(workspace_id=1, account_id=11),
        SimpleNamespace(workspace_id=3, account_id=33),
    ]
    calls: list[tuple[int, int]] = []

    monkeypatch.setattr(
        kaspi_order_polling,
        "list_workspace_kaspi_connections",
        lambda _session: connections,
    )

    async def reconcile(connection, *, batch_size, time_budget_seconds):
        assert time_budget_seconds == kaspi_order_polling.MAINTENANCE_WORK_BUDGET_SECONDS
        calls.append((connection.workspace_id, batch_size))
        return SimpleNamespace(
            checked=batch_size,
            found=batch_size,
            imported=0,
            updated=0,
            missing=0,
            errors=(),
        )

    monkeypatch.setattr(kaspi_order_polling, "reconcile_active_orders", reconcile)
    asyncio.run(kaspi_order_polling.run_maintenance_cycle())

    assert calls == [
        (1, kaspi_order_polling.MAINTENANCE_RECONCILIATION_BATCH_SIZE),
        (3, kaspi_order_polling.MAINTENANCE_RECONCILIATION_BATCH_SIZE),
    ]
    assert kaspi_order_polling.MAINTENANCE_LAST_RUN["mode"] == "active_reconciliation"
    assert kaspi_order_polling.MAINTENANCE_LAST_RUN["status"] == "completed"


def test_fast_polling_applies_the_same_cycle_to_every_kaspi_workspace(monkeypatch) -> None:
    connections = [
        SimpleNamespace(workspace_id=1, account_id=11),
        SimpleNamespace(workspace_id=2, account_id=22),
    ]
    observed: list[tuple[int, int, str, int | None, bool]] = []

    monkeypatch.setattr(
        kaspi_order_polling,
        "list_workspace_kaspi_connections",
        lambda _session: connections,
    )

    async def run_account(connection, *, days, mode, lookback_minutes, enrich_products):
        observed.append(
            (
                connection.workspace_id,
                days,
                mode,
                lookback_minutes,
                enrich_products,
            )
        )
        return {
            "workspace_id": connection.workspace_id,
            "account_id": connection.account_id,
            "status": "completed",
        }

    monkeypatch.setattr(kaspi_order_polling, "_run_account_cycle", run_account)

    asyncio.run(
        kaspi_order_polling.run_poll_cycle(
            days=1,
            mode="fast",
            lookback_minutes=20,
            enrich_products=True,
        )
    )

    assert observed == [
        (1, 1, "fast", 20, True),
        (2, 1, "fast", 20, True),
    ]
    assert [item["workspace_id"] for item in kaspi_order_polling.LAST_RUN["accounts"]] == [1, 2]


def test_one_failed_account_does_not_skip_the_next_workspace(monkeypatch) -> None:
    connections = [
        SimpleNamespace(workspace_id=1, account_id=11),
        SimpleNamespace(workspace_id=2, account_id=22),
    ]
    observed: list[int] = []

    monkeypatch.setattr(
        kaspi_order_polling,
        "list_workspace_kaspi_connections",
        lambda _session: connections,
    )

    async def run_account(connection, **_options):
        observed.append(connection.workspace_id)
        if connection.workspace_id == 1:
            raise RuntimeError("BARWORK temporary failure")
        return {
            "workspace_id": connection.workspace_id,
            "account_id": connection.account_id,
            "status": "completed",
        }

    monkeypatch.setattr(kaspi_order_polling, "_run_account_cycle", run_account)

    asyncio.run(
        kaspi_order_polling.run_poll_cycle(
            days=1,
            mode="fast",
            lookback_minutes=20,
            enrich_products=False,
        )
    )

    assert observed == [1, 2]
    assert kaspi_order_polling.LAST_RUN["status"] == "failed"
    assert kaspi_order_polling.LAST_RUN["accounts"] == [
        {
            "workspace_id": 1,
            "account_id": 11,
            "mode": "fast",
            "status": "failed",
            "errors": 1,
            "message": "RuntimeError: BARWORK temporary failure",
        },
        {
            "workspace_id": 2,
            "account_id": 22,
            "status": "completed",
        },
    ]


def test_manual_rebuild_marks_orders_ready_before_product_enrichment(monkeypatch) -> None:
    job_id = "manual-rebuild"
    commerce_api.RAW_JOBS.clear()
    commerce_api.RAW_JOBS[job_id] = {
        "id": job_id,
        "status": "queued",
        "orders_count": 56,
        "errors": [],
    }
    observed: list[bool] = []

    async def run_raw(*_args, **_kwargs) -> None:
        commerce_api.RAW_JOBS[job_id]["status"] = "completed"

    async def run_enrichment(*_args, **_kwargs) -> None:
        observed.append(commerce_api.RAW_JOBS[job_id]["orders_ready"])

    monkeypatch.setattr(commerce_api, "run_job", run_raw)
    monkeypatch.setattr(
        commerce_api,
        "create_product_enrichment_job",
        lambda **_kwargs: "enrichment-job",
    )
    monkeypatch.setattr(commerce_api, "run_product_enrichment_job", run_enrichment)
    monkeypatch.setattr(
        commerce_api,
        "public_product_enrichment_job",
        lambda _job_id: {
            "status": "completed",
            "processed": 0,
            "total": 0,
            "updated": 0,
            "linked": 0,
            "allocated": 0,
            "request_count": 0,
            "errors": [],
        },
    )

    asyncio.run(
        commerce_api._run_full_kaspi_rebuild(
            job_id,
            days=7,
            api_token="token",
            marketplace_account_id=2,
        )
    )

    assert observed == [True]
    assert commerce_api.RAW_JOBS[job_id]["orders_ready"] is True
    assert commerce_api.RAW_JOBS[job_id]["status"] == "completed"


def test_orders_ui_stops_loading_once_orders_are_persisted() -> None:
    source = Path(__file__).resolve().parents[1] / "backend" / "app" / "static" / "orders.js"
    script = source.read_text(encoding="utf-8")
    assert "job.orders_ready === true" in script


def test_failed_catchup_does_not_replace_fast_intake_or_retry_immediately(monkeypatch):
    stop = asyncio.Event()
    clock = [0.0]
    windows = []
    fast_count = [0]

    async def run_cycle(**options):
        windows.append(options['lookback_minutes'])
        status = options.get('status_store', kaspi_order_polling.LAST_RUN)
        status['status'] = 'failed' if options['lookback_minutes'] == 1440 else 'completed'
        if options['lookback_minutes'] == 20:
            fast_count[0] += 1

    async def wait(_stop, _seconds):
        await asyncio.sleep(0)
        clock[0] += 60 if fast_count[0] == 1 else 901
        if fast_count[0] == 3:
            stop.set()
        return stop.is_set()

    monkeypatch.setattr(kaspi_order_polling, 'polling_enabled', lambda: True)
    monkeypatch.setattr(kaspi_order_polling, 'polling_startup_delay_seconds', lambda: 0)
    monkeypatch.setattr(kaspi_order_polling, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(kaspi_order_polling, '_wait_or_stop', wait)
    monkeypatch.setattr(kaspi_order_polling, 'run_poll_cycle', run_cycle)
    asyncio.run(kaspi_order_polling.polling_loop(stop))
    assert windows == [20, 1440, 20, 20, 1440]
    assert kaspi_order_polling.LAST_RUN['status'] == 'completed'
    assert kaspi_order_polling.LAST_RUN['catchup']['status'] == 'failed'


def test_order_error_categories_do_not_expose_request_details():
    errors = [
        {"kind":"http_or_json_error", "error":"Client error '403 Forbidden' for url 'https://example/orders?secret=hidden'"},
        {"kind":"timeout", "error":"ReadTimeout"},
    ]
    assert kaspi_order_polling._raw_error_categories(errors) == ['http_403', 'timeout']


def test_slow_catchup_leaves_minute_polling_available(monkeypatch):
    stop = asyncio.Event()
    started = asyncio.Event()
    hooks = []
    clock = [0.0]

    async def run_cycle(**options):
        if options["lookback_minutes"] == kaspi_order_polling.CATCHUP_LOOKBACK_MINUTES:
            hooks.append("catchup_started")
            assert not kaspi_order_polling.order_sync_lock().locked()
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                hooks.append("catchup_stopped")
        else:
            assert kaspi_order_polling.order_sync_lock().locked()
            kaspi_order_polling.LAST_RUN["status"] = "completed"
            hooks.append("minute")
            if hooks.count("minute") == 3:
                stop.set()

    async def wait(_stop, _seconds):
        await started.wait()
        clock[0] += 901
        return stop.is_set()

    monkeypatch.setattr(kaspi_order_polling, "LAST_RUN", {})
    monkeypatch.setattr(kaspi_order_polling, "polling_enabled", lambda: True)
    monkeypatch.setattr(kaspi_order_polling, "polling_startup_delay_seconds", lambda: 0)
    monkeypatch.setattr(kaspi_order_polling, "monotonic", lambda: clock[0])
    monkeypatch.setattr(kaspi_order_polling, "_wait_or_stop", wait)
    monkeypatch.setattr(kaspi_order_polling, "run_poll_cycle", run_cycle)

    asyncio.run(kaspi_order_polling.polling_loop(stop))

    assert hooks == ["minute", "catchup_started", "minute", "minute", "catchup_stopped"]
    assert kaspi_order_polling.LAST_RUN["status"] == "completed"
    assert kaspi_order_polling.LAST_RUN["catchup"]["status"] == "cancelled"


def test_catchup_requests_entries_once_and_only_for_missing_orders(monkeypatch):
    job_id = kaspi_raw_receiver_jobs.create_job(
        days=1, lookback_minutes=1440, marketplace_account_id=11,
        states=("NEW",), missing_orders_only=True,
    )
    job = kaspi_raw_receiver_jobs.JOBS[job_id]
    recent = job["to_ms"] - 1000
    duplicate_pages = [
        {"id": "already-synced", "attributes": {"state": "NEW", "creationDate": recent}},
        {"id": "missed", "attributes": {"state": "NEW", "creationDate": recent}},
        {"id": "outside-window", "attributes": {"state": "NEW", "creationDate": job["from_ms"] - 1}},
    ]
    list_reads = []
    detail_reads = []
    saved = []

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def get(self, url, **kwargs):
            assert url == "/orders"
            list_reads.append(kwargs["params"])
            return httpx.Response(
                200,
                request=httpx.Request("GET", "https://example.test/orders"),
                json={"data": duplicate_pages, "meta": {"pageCount": 1}},
            )

    async def entries(_client, *, order_id, headers):
        detail_reads.append(order_id)
        return [{"id": "line-1", "attributes": {"name": "Recovered order line"}}]

    def find_missing(orders, account_id):
        assert account_id == 11
        assert {row["id"] for row in orders} == {"already-synced", "missed"}
        return [order for order in orders if order["id"] == "missed"]

    async def persist(orders, **options):
        assert options["missing_orders_only"] is True
        saved.extend(orders)
        return len(orders), 0

    monkeypatch.setattr(kaspi_raw_receiver_jobs.httpx, "AsyncClient", lambda **kwargs: Client())
    monkeypatch.setattr(kaspi_raw_receiver_jobs, "_fetch_entries", entries)
    monkeypatch.setattr(kaspi_raw_receiver_jobs, "_missing_orders", find_missing)
    monkeypatch.setattr(kaspi_raw_receiver_jobs, "_persist_orders_in_batches", persist)
    asyncio.run(kaspi_raw_receiver_jobs.run_job(job_id, api_token="test-token"))

    assert len(list_reads) == 2
    assert detail_reads == ["missed"]
    assert [order["id"] for order in saved] == ["missed"]
    assert saved[0]["attributes"]["entries"][0]["id"] == "line-1"
    assert job["status"] == "completed"
    assert (job["orders_count"], job["imported_count"], job["updated_count"]) == (2, 1, 0)


def test_catchup_rechecks_account_before_writing_a_fetched_order(db_session, monkeypatch):
    account = MarketplaceAccount(provider="kaspi", external_account_id="bar", display_name="BARWORK")
    db_session.add(account)
    db_session.flush()
    existing = MarketplaceOrder(
        marketplace_account_id=account.id, external_order_id="saved-during-fetch",
        status="delivered", original_status="COMPLETED", total_amount=100,
    )
    db_session.add(existing)
    db_session.commit()
    monkeypatch.setattr(
        kaspi_raw_receiver_jobs, "SessionLocal",
        sessionmaker(bind=db_session.get_bind(), expire_on_commit=False),
    )
    account_id = account.id
    payloads = [
        {
            "id": external_id,
            "attributes": {
                "code": str(index + 1), "status": "ACCEPTED_BY_MERCHANT", "state": "NEW",
                "totalPrice": 100, "creationDate": int(datetime.now(UTC).timestamp() * 1000),
            },
        }
        for index, external_id in enumerate(("saved-during-fetch", "missed"))
    ]
    imported, updated = kaspi_raw_receiver_jobs._persist_orders(
        payloads, timezone_name="Asia/Almaty", marketplace_account_id=account_id,
        missing_orders_only=True,
    )

    db_session.refresh(existing)
    assert existing.status == "delivered"
    assert (imported, updated) == (1, 0)
    assert db_session.scalar(
        select(MarketplaceOrder).where(MarketplaceOrder.external_order_id == "missed")
    ) is not None
