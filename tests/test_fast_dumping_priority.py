from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from backend.app import fast_dumping_agent_api as agent_api
from backend.app import fast_dumping_service as service
from backend.app.fast_dumping_api import list_fast_dumping_products
from backend.app.fast_dumping_models import FastDumpingJob, FastDumpingPolicy, FastDumpingState
from backend.app.fast_dumping_priority import PERIODIC_BUDGET_PER_MINUTE, priority_intervals, refresh_scan_priorities
from backend.app.models import MarketplaceAccount, MarketplaceOrder, MarketplaceOrderLine, Product
from backend.app.workspace_context import workspace_context
from backend.app.workspace_models import Workspace


NOW = datetime(2026, 12, 19, 8, 0, tzinfo=UTC)


def _product(db, name, *, workspace_id=1, sale_enabled=True):
    product = Product(workspace_id=workspace_id, kaspi_product_id=name, name=name, sale_enabled=sale_enabled)
    db.add(product)
    db.flush()
    policy = FastDumpingPolicy(workspace_id=workspace_id, product_id=product.id)
    db.add(policy)
    db.flush()
    state = service.ensure_state(db, policy=policy, workspace_id=workspace_id)
    state.inventory_on_hand = 5
    return product, policy, state


def _order(db, account, product, reference, status="delivered", *, age=1, copies=1):
    order = MarketplaceOrder(
        workspace_id=account.workspace_id, marketplace_account_id=account.id, external_order_id=reference,
        status=status, ordered_at=NOW - timedelta(days=age), delivered_at=NOW - timedelta(hours=1),
        total_amount=3000,
    )
    db.add(order)
    db.flush()
    for index in range(copies):
        db.add(MarketplaceOrderLine(
            workspace_id=account.workspace_id, marketplace_order_id=order.id, external_line_id=str(index),
            product_id=product.id, title=product.name, quantity=1, unit_price=3000, line_total=3000,
        ))


def test_growing_fast_catalog_keeps_priority_slots_and_capacity():
    for size in (153, 208, 600, 1600):
        products = set(range(size))
        scores = {pid: (1, 1, 1, Decimal(50)) for pid in products}
        plan = priority_intervals(products, products, scores)
        assert Counter(tier for tier, _ in plan.values()) == {"A": 6, "B": 18, "C": size - 24}
        assert sum(60 / interval for _, interval in plan.values()) <= PERIODIC_BUDGET_PER_MINUTE + 1e-9
        assert plan[0] == ("A", 600)
        assert plan[23] == ("B", 1800)
        assert plan[24][1] >= 7200
    assert plan[24][1] > 7200


def test_accounting_rank_is_workspace_scoped_and_counts_distinct_issued_orders(db_session):
    db_session.add_all([Workspace(id=1, slug="shop1", name="Shop 1"), Workspace(id=2, slug="shop2", name="Shop 2")])
    account1 = MarketplaceAccount(workspace_id=1, provider="kaspi", external_account_id="one", display_name="One")
    account2 = MarketplaceAccount(workspace_id=2, provider="kaspi", external_account_id="two", display_name="Two")
    for account in (account1, account2):
        with workspace_context(account.workspace_id):
            db_session.add(account)
            db_session.flush()
    with workspace_context(1):
        products = [_product(db_session, f"sku-{i}") for i in range(8)]
        withdrawn, _, withdrawn_state = _product(db_session, "withdrawn", sale_enabled=False)
        withdrawn.sale_state_overridden = True
        for i, (product, _, _) in enumerate(products[:5]):
            _order(db_session, account1, product, f"top-{i}-1")
            _order(db_session, account1, product, f"top-{i}-2")
        first, second, cancelled = products[5][0], products[6][0], products[7][0]
        _order(db_session, account1, first, "duplicate", age=4, copies=3)
        _order(db_session, account1, second, "fresh")
        _order(db_session, account1, cancelled, "cancel", status="cancelled")
        db_session.flush()
    with workspace_context(2):
        _order(db_session, account2, first, "unrelated-shop")
        db_session.commit()
    with workspace_context(1):
        refresh_scan_priorities(db_session, 1, NOW)
        db_session.commit()
        db_session.expire_all()
        assert products[5][2].scan_priority == "B"
        assert products[6][2].scan_priority == "A"
        assert products[7][2].scan_priority == "C"
        assert withdrawn_state.scan_priority is None
        payload = list_fast_dumping_products(db_session)
        assert {row["product_id"]: row["state"]["scan_priority"] for row in payload["items"]}[second.id] == "A"
        promoted = products[7][2]
        promoted.last_scanned_at = NOW
        promoted.next_scan_at = NOW + timedelta(hours=2)
        for i in range(3):
            _order(db_session, account1, cancelled, f"new-demand-{i}")
        db_session.commit()
        refresh_scan_priorities(db_session, 1, NOW + timedelta(minutes=31))
        db_session.commit()
        db_session.expire_all()
        assert promoted.scan_priority == "A"
        assert service._aware(promoted.next_scan_at) == NOW + timedelta(minutes=10)


def test_pacing_survives_session_restart_and_leaves_offer_lane_open(db_session, monkeypatch):
    db_session.add_all([Workspace(id=1, slug="shop1", name="Shop 1", fast_scan_priority_refreshed_at=NOW),
                        Workspace(id=2, slug="shop2", name="Shop 2", fast_scan_priority_refreshed_at=NOW)])
    db_session.flush()
    ids = {}
    for workspace_id in (1, 2):
        with workspace_context(workspace_id):
            for name in ("hot", "cold", "verify"):
                _, policy, state = _product(db_session, name, workspace_id=workspace_id)
                state.scan_priority = "A" if name == "hot" else "C"
                job, _ = service.queue_scan(db_session, policy=policy, workspace_id=workspace_id, reason="scheduled")
                if name == "verify":
                    job.status = "queued_verify"
                ids[workspace_id, name] = job.id
            db_session.commit()
    monkeypatch.setattr(service, "utcnow", lambda: NOW)
    monkeypatch.setattr(service, "_AUTO_SCAN_STREAK", {})
    with workspace_context(1):
        claimed = service.claim_job(db_session, workspace_id=1, agent_id="agent", queue_lane="scan", maintain_queue=False)
        assert claimed.id == ids[1, "hot"]
        db_session.commit()
    with Session(db_session.bind) as restarted:
        with workspace_context(1):
            assert service.claim_job(restarted, workspace_id=1, agent_id="agent", queue_lane="scan", maintain_queue=False) is None
            assert restarted.info[service.SCAN_CLAIM_WAIT_KEY] == NOW + timedelta(seconds=20)
            offer = service.claim_job(restarted, workspace_id=1, agent_id="agent", queue_lane="offer", maintain_queue=False)
            assert offer.id == ids[1, "verify"]
            restarted.commit()
        with workspace_context(2):
            other_shop = service.claim_job(restarted, workspace_id=2, agent_id="agent", queue_lane="scan", maintain_queue=False)
            assert other_shop.id == ids[2, "hot"]
            restarted.commit()
        monkeypatch.setattr(service, "utcnow", lambda: NOW + timedelta(seconds=20))
        with workspace_context(1):
            next_scan = service.claim_job(restarted, workspace_id=1, agent_id="agent", queue_lane="scan", maintain_queue=False)
            assert next_scan.id == ids[1, "cold"]


def test_priority_interval_does_not_extend_legacy_manual_or_write_cooldown(db_session):
    with workspace_context(1):
        _, policy, state = _product(db_session, "cold")
        state.scan_priority = "C"
        state.priority_scan_interval_seconds = 7200
        state.last_scanned_at = NOW
        state.last_applied_at = NOW
        state.next_scan_at = service._next_scan(policy, state=state, now=NOW)
        assert state.next_scan_at == NOW + timedelta(hours=2)
        assert service.manual_scan_allowed_at(state, policy) == NOW + timedelta(minutes=10)
        assert service._next_write_allowed_at(state, policy) == NOW + timedelta(minutes=10)


def test_agent_is_told_when_its_scan_slot_opens(db_session, monkeypatch):
    db_session.add(Workspace(id=1, slug="shop1", name="Shop 1",
                             fast_scan_priority_refreshed_at=NOW,
                             fast_next_scan_claim_at=NOW + timedelta(seconds=5.5)))
    db_session.commit()
    monkeypatch.setattr(service, "utcnow", lambda: NOW)
    monkeypatch.setattr(agent_api, "_now", lambda: NOW)
    monkeypatch.setattr(agent_api, "_validate_workspace_merchant", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_api, "_CLAIM_NOT_BEFORE", {})
    monkeypatch.setattr(agent_api, "_LANE_IDLE_UNTIL", {})
    monkeypatch.setattr(agent_api, "_CLAIMS_IN_FLIGHT", set())
    monkeypatch.setattr(agent_api, "_HEARTBEATS", {})
    payload = agent_api.FastAgentIdentity(agent_id="agent", merchant_uid="merchant", queue_lane="scan")
    assert agent_api.claim(payload, db_session) == {"job": None, "retry_after_seconds": 6, "throttled": True}


def test_due_priority_a_takes_next_free_queue_slot_before_older_background_scan(db_session):
    with workspace_context(1):
        now = NOW
        for i in range(23):
            _, policy, _ = _product(db_session, f"queued-{i}")
            service.queue_scan(db_session, policy=policy, workspace_id=1, reason="scheduled")
        _, _, cold = _product(db_session, "older-c")
        cold.scan_priority = "C"
        cold.next_scan_at = now - timedelta(minutes=25)
        _, _, hot = _product(db_session, "due-a")
        hot.scan_priority = "A"
        hot.next_scan_at = now - timedelta(minutes=1)
        db_session.commit()
        assert service.schedule_due_scans(db_session, workspace_id=1, now=now,
                                         priority_active=True, recover_inventory_transitions=False) == 1
        assert hot.active_job_id is not None
        assert cold.active_job_id is None


def test_unlinked_scan_does_not_use_a_slot_in_the_active_queue(db_session):
    with workspace_context(1):
        product, policy, state = _product(db_session, "current-product")
        db_session.add_all([
            FastDumpingJob(workspace_id=1, policy_id=policy.id, product_id=product.id,
                           status="queued_scan", reason="scheduled")
            for _ in range(24)
        ])
        state.next_scan_at = NOW
        db_session.commit()
        assert service.schedule_due_scans(db_session, workspace_id=1, now=NOW,
                                         priority_active=True, recover_inventory_transitions=False) == 1
        assert state.active_job_id is not None
