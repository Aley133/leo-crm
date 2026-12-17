from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
import threading

import pytest

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import kaspi_active_order_reconciliation, kaspi_raw_receiver_jobs
from backend.app.cancelled_returns import HANDOFF, add_event
from backend.app.db import Base
from backend.app.models import (
    MarketplaceAccount,
    MarketplaceImportCheckpoint,
    MarketplaceOrder,
)


class ExactCodeTransport:
    def __init__(self, payloads: dict[str, dict | None]) -> None:
        self.payloads = payloads
        self.calls: list[str] = []
        self.closed = False

    def fetch_order_by_code(self, order_code: str):
        self.calls.append(order_code)
        return self.payloads.get(order_code)

    def close(self) -> None:
        self.closed = True


def _factory():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False), engine


def _order(
    account: MarketplaceAccount,
    *,
    code: str,
    status: str,
    days_ago: int,
) -> MarketplaceOrder:
    return MarketplaceOrder(
        marketplace_account_id=account.id,
        external_order_id=f"external-{code}",
        external_code=code,
        status=status,
        original_status=status.upper(),
        currency="KZT",
        total_amount=Decimal("5000"),
        ordered_at=datetime(2026, 8, 3, tzinfo=UTC) - timedelta(days=days_ago),
        version=1,
    )


def test_old_nonterminal_order_is_reconciled_outside_creation_window(monkeypatch) -> None:
    factory, engine = _factory()
    try:
        with factory() as session:
            with session.begin():
                account = MarketplaceAccount(
                    provider="kaspi",
                    external_account_id="merchant-old-order",
                    display_name="BARWORK",
                    timezone="Asia/Almaty",
                )
                session.add(account)
                session.flush()
                account_id = account.id
                session.add_all(
                    [
                        _order(account, code="1020000001", status="assembly", days_ago=30),
                        _order(account, code="1020000002", status="delivered", days_ago=31),
                    ]
                )
                other_account = MarketplaceAccount(
                    provider="kaspi",
                    external_account_id="merchant-other-workspace",
                    display_name="LeoXpress",
                    timezone="Asia/Almaty",
                )
                session.add(other_account)
                session.flush()
                session.add(
                    _order(
                        other_account,
                        code="1020000003",
                        status="assembly",
                        days_ago=45,
                    )
                )

        transport = ExactCodeTransport(
            {
                "1020000001": {
                    "id": "external-1020000001",
                    "attributes": {
                        "code": "1020000001",
                        "status": "ARCHIVED",
                        "state": "ARCHIVE",
                        "currency": "KZT",
                        "totalPrice": "5000",
                        "creationDate": int(
                            datetime(2026, 7, 4, tzinfo=UTC).timestamp() * 1000
                        ),
                    },
                }
            }
        )
        connection = SimpleNamespace(
            account_id=account_id,
            timezone="Asia/Almaty",
            transport=lambda **_options: transport,
        )
        monkeypatch.setattr(kaspi_active_order_reconciliation, "SessionLocal", factory)
        monkeypatch.setattr(kaspi_raw_receiver_jobs, "SessionLocal", factory)

        result = asyncio.run(
            kaspi_active_order_reconciliation.reconcile_active_orders(connection)
        )

        assert result.checked == 1
        assert result.found == 1
        assert result.updated == 1
        assert transport.calls == ["1020000001"]
        assert transport.closed is True
        with factory() as session:
            repaired = session.scalar(
                select(MarketplaceOrder).where(
                    MarketplaceOrder.external_code == "1020000001"
                )
            )
            terminal = session.scalar(
                select(MarketplaceOrder).where(
                    MarketplaceOrder.external_code == "1020000002"
                )
            )
            assert repaired is not None and repaired.status == "delivered"
            assert terminal is not None and terminal.status == "delivered"
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_confirmed_handoff_in_packaging_is_repaired_without_skipping_the_cursor(monkeypatch) -> None:
    factory, engine = _factory()
    try:
        with factory.begin() as session:
            account = MarketplaceAccount(provider="kaspi", external_account_id="priority-handoff",
                display_name="BARWORK", timezone="Asia/Almaty")
            session.add(account)
            session.flush()
            account_id = account.id
            regular, next_regular, waiting = [
                _order(account, code=code, status="assembly", days_ago=2)
                for code in ("1020000050", "1020000051", "1020000052")
            ]
            session.add_all((regular, next_regular, waiting))
            session.flush()
            regular_id = regular.id
            code = waiting.external_code
            transmitted = datetime.now(UTC) - timedelta(days=1)
            add_event(waiting, HANDOFF, transmitted)

        transport = ExactCodeTransport({code: {"id": f"external-{code}", "attributes": {
            "code": code, "status": "ACCEPTED_BY_MERCHANT", "state": "KASPI_DELIVERY",
            "totalPrice": "5000", "deliveryCostForSeller": 0,
            "kaspiDelivery": {"courierTransmissionDate": int(transmitted.timestamp() * 1000)},
        }}})
        connection = SimpleNamespace(account_id=account_id, timezone="Asia/Almaty",
            transport=lambda **_options: transport)
        monkeypatch.setattr(kaspi_active_order_reconciliation, "SessionLocal", factory)
        monkeypatch.setattr(kaspi_raw_receiver_jobs, "SessionLocal", factory)

        result = asyncio.run(kaspi_active_order_reconciliation.reconcile_active_orders(connection, batch_size=2))

        assert result.checked == 2 and result.updated == 1
        assert set(transport.calls) == {"1020000050", code}
        with factory() as session:
            repaired = session.scalar(select(MarketplaceOrder).where(MarketplaceOrder.external_code == code))
            checkpoint = session.scalar(select(MarketplaceImportCheckpoint).where(
                MarketplaceImportCheckpoint.stream_name == "active_order_reconciliation"))
            assert repaired.status == "shipping"
            assert checkpoint.cursor == str(regular_id)
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_one_exact_lookup_failure_does_not_block_other_active_orders(monkeypatch) -> None:
    factory, engine = _factory()
    try:
        with factory() as session:
            with session.begin():
                account = MarketplaceAccount(
                    provider="kaspi",
                    external_account_id="merchant-partial-repair",
                    display_name="LeoXpress",
                    timezone="Asia/Almaty",
                )
                session.add(account)
                session.flush()
                account_id = account.id
                session.add_all(
                    [
                        _order(account, code="1020000010", status="assembly", days_ago=12),
                        _order(account, code="1020000011", status="shipping", days_ago=14),
                    ]
                )

        class PartialTransport(ExactCodeTransport):
            def fetch_order_by_code(self, order_code: str):
                self.calls.append(order_code)
                if order_code == "1020000010":
                    raise TimeoutError("temporary Kaspi timeout")
                return {
                    "id": f"external-{order_code}",
                    "attributes": {
                        "code": order_code,
                        "status": "COMPLETED",
                        "state": "ARCHIVE",
                        "currency": "KZT",
                        "totalPrice": "5000",
                    },
                }

        transport = PartialTransport({})
        connection = SimpleNamespace(
            account_id=account_id,
            timezone="Asia/Almaty",
            transport=lambda **_options: transport,
        )
        monkeypatch.setattr(kaspi_active_order_reconciliation, "SessionLocal", factory)
        monkeypatch.setattr(kaspi_raw_receiver_jobs, "SessionLocal", factory)

        result = asyncio.run(
            kaspi_active_order_reconciliation.reconcile_active_orders(connection)
        )

        assert result.checked == 2
        assert result.found == 1
        assert result.updated == 1
        assert len(result.errors) == 1
        with factory() as session:
            repaired = session.scalar(
                select(MarketplaceOrder).where(
                    MarketplaceOrder.external_code == "1020000011"
                )
            )
            assert repaired is not None and repaired.status == "delivered"
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_active_order_reconciliation_is_bounded_and_advances_durable_cursor(
    monkeypatch,
) -> None:
    factory, engine = _factory()
    try:
        with factory() as session:
            with session.begin():
                account = MarketplaceAccount(
                    provider="kaspi",
                    external_account_id="merchant-bounded-repair",
                    display_name="BARWORK",
                    timezone="Asia/Almaty",
                )
                session.add(account)
                session.flush()
                account_id = account.id
                orders = [
                    _order(
                        account,
                        code=f"103000{index:04d}",
                        status="assembly",
                        days_ago=20,
                    )
                    for index in range(25)
                ]
                session.add_all(orders)

        payloads = {
            f"103000{index:04d}": {
                "id": f"external-103000{index:04d}",
                "attributes": {
                    "code": f"103000{index:04d}",
                    "status": "COMPLETED",
                    "state": "ARCHIVE",
                    "currency": "KZT",
                    "totalPrice": "5000",
                },
            }
            for index in range(25)
        }
        transport = ExactCodeTransport(payloads)
        connection = SimpleNamespace(
            account_id=account_id,
            timezone="Asia/Almaty",
            transport=lambda **_options: transport,
        )
        monkeypatch.setattr(kaspi_active_order_reconciliation, "SessionLocal", factory)
        monkeypatch.setattr(kaspi_raw_receiver_jobs, "SessionLocal", factory)

        first = asyncio.run(
            kaspi_active_order_reconciliation.reconcile_active_orders(
                connection,
                batch_size=10,
            )
        )
        second = asyncio.run(
            kaspi_active_order_reconciliation.reconcile_active_orders(
                connection,
                batch_size=10,
            )
        )

        assert first.checked == 10
        assert second.checked == 10
        assert len(transport.calls) == 20
        assert len(set(transport.calls)) == 20
        with factory() as session:
            checkpoint = session.scalar(
                select(MarketplaceImportCheckpoint).where(
                    MarketplaceImportCheckpoint.marketplace_account_id == account_id,
                    MarketplaceImportCheckpoint.stream_name
                    == kaspi_active_order_reconciliation.RECONCILIATION_CHECKPOINT_STREAM,
                )
            )
            assert checkpoint is not None
            assert checkpoint.cursor is not None
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_reconciliation_yields_at_budget_with_committed_cursor(monkeypatch) -> None:
    references = tuple(
        kaspi_active_order_reconciliation.ActiveOrderReference(i, str(i))
        for i in range(1, 13)
    )
    clock = [0.0]
    cursors: list[str] = []
    fetches: list[list[int]] = []
    monkeypatch.setattr(kaspi_active_order_reconciliation, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        kaspi_active_order_reconciliation, "_load_active_order_references",
        lambda **_options: (references, "12"),
    )

    def fetch(_connection, chunk):
        fetches.append([ref.order_id for ref in chunk])
        return [{"id": ref.external_code} for ref in chunk], 0, ()

    async def persist(payloads, **_options):
        clock[0] += 35
        return 0, len(payloads)

    monkeypatch.setattr(kaspi_active_order_reconciliation, "_fetch_active_order_payloads", fetch)
    monkeypatch.setattr(kaspi_active_order_reconciliation, "_persist_orders_in_batches", persist)
    monkeypatch.setattr(
        kaspi_active_order_reconciliation, "_save_reconciliation_cursor",
        lambda **options: cursors.append(options["cursor"]),
    )
    result = asyncio.run(kaspi_active_order_reconciliation.reconcile_active_orders(
        SimpleNamespace(account_id=1, timezone="Asia/Almaty"),
        time_budget_seconds=30,
    ))
    assert result.checked == result.found == result.updated == 5
    assert cursors == ["5"]
    assert fetches == [[1, 2, 3, 4, 5]]


def test_cancelled_reconciliation_finishes_current_group_and_checkpoint(monkeypatch) -> None:
    references = tuple(
        kaspi_active_order_reconciliation.ActiveOrderReference(i, str(i))
        for i in range(1, 13)
    )
    cursors: list[str] = []
    monkeypatch.setattr(
        kaspi_active_order_reconciliation, "_load_active_order_references",
        lambda **_options: (references, "12"),
    )
    monkeypatch.setattr(
        kaspi_active_order_reconciliation, "_fetch_active_order_payloads",
        lambda _connection, chunk: ([{"id": ref.external_code} for ref in chunk], 0, ()),
    )
    monkeypatch.setattr(
        kaspi_active_order_reconciliation, "_save_reconciliation_cursor",
        lambda **options: cursors.append(options["cursor"]),
    )

    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def persist(payloads, **_options):
            if payloads[0]["id"] == "6":
                entered.set()
                await release.wait()
            return 0, len(payloads)

        monkeypatch.setattr(kaspi_active_order_reconciliation, "_persist_orders_in_batches", persist)
        task = asyncio.create_task(kaspi_active_order_reconciliation.reconcile_active_orders(
            SimpleNamespace(account_id=1, timezone="Asia/Almaty"),
        ))
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert cursors == ["5"]
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cursors == ["5", "10"]

    asyncio.run(scenario())


def test_cancelled_raw_persistence_waits_for_transaction_worker(monkeypatch) -> None:
    entered = threading.Event()
    release = threading.Event()
    committed = threading.Event()

    def persist(_payloads, **_options):
        entered.set()
        assert release.wait(timeout=5)
        committed.set()
        return 0, 1

    monkeypatch.setattr(kaspi_raw_receiver_jobs, "_persist_orders", persist)

    async def scenario():
        task = asyncio.create_task(kaspi_raw_receiver_jobs._persist_orders_in_batches(
            [{"id": "one"}], timezone_name="Asia/Almaty",
        ))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert committed.is_set()

    asyncio.run(scenario())
