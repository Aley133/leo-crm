from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import pytest

from sqlalchemy import event, select

from backend.app.dumping_service import calculate_safe_floor
from backend.app.fast_dumping_agent_api import _validate_workspace_merchant
from backend.app.fast_dumping_api import (
    FastDumpingPolicyUpsert,
    list_fast_dumping_products,
    read_fast_dumping_offers,
    run_fast_dumping_now,
)
from backend.app.fast_dumping_models import (
    FastDumpingJob,
    FastDumpingPolicy,
    FastDumpingState,
)
from backend.app.fast_dumping_pricing import decide_fast_price
from backend.app.fast_dumping_service import (
    _refresh_owned_cycle_anchor,
    claim_job,
    complete_apply,
    complete_scan,
    complete_verification,
    ensure_state,
    normalize_market_snapshot,
    prepare_apply,
    prune_fast_dumping_history,
    queue_scan,
    recover_expired_leases,
    schedule_due_scans,
    serialize_claimed_job,
)
from backend.app.product_test_models import ProductTestItem  # register tables before fixture
from backend.app.inventory_models import InventoryBatch
from backend.app.models import MarketplaceAccount, Product
from backend.app.workspace_context import workspace_context
from backend.app.workspace_models import KaspiAccountCredential, Workspace
from tools.kaspi_fast_dumping_scanner import (
    _delivery_days,
    _kaspi_timezone,
    _merchant_id,
    _own_match,
    _owned_peer_match,
    _page_visible_price,
    _select_delivery_aware_competitor,
)


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("existing_scan", [False, True])
def test_existing_preorder_with_fifo_recovers_before_hour_deadline(db_session, existing_scan):
    from backend.app.fast_dumping_service import schedule_due_scans
    product, batch, policy, state = _seed_fast_product(db_session, quantity=16)
    with workspace_context(1):
        state.inventory_on_hand = 16
        state.last_applied_at = datetime.now(UTC)
        state.next_scan_at = datetime.now(UTC) + timedelta(hours=1)
        db_session.add(FastDumpingJob(workspace_id=1, product_id=product.id,
            policy_id=policy.id, status="applied", completed_at=datetime.now(UTC),
            decision_json={"fulfillment_mode": "preorder", "stock_count": 5}))
        if existing_scan:
            job, _ = queue_scan(db_session, policy=policy, workspace_id=1, reason="scheduled")
            job.not_before_at = datetime.now(UTC) + timedelta(hours=1)
        db_session.commit()
        schedule_due_scans(db_session, workspace_id=1)
        db_session.commit()
        priority = db_session.get(FastDumpingJob, state.active_job_id)
        assert priority.reason == "inventory_priority:recover_existing_fifo"
        assert priority.not_before_at is None
        first_id = priority.id
        schedule_due_scans(db_session, workspace_id=1)
        assert state.active_job_id == first_id
    assert _claim(db_session, 1).id == first_id


@pytest.mark.parametrize("priority_active", [False, True])
def test_due_preorder_with_fifo_gets_only_one_scan_without_autoflush(db_session, priority_active):
    product, batch, policy, state = _seed_fast_product(db_session, quantity=4)
    with workspace_context(1):
        state.inventory_on_hand = 4
        state.next_scan_at = datetime.now(UTC) - timedelta(minutes=1)
        db_session.add(FastDumpingJob(
            workspace_id=1,
            product_id=product.id,
            policy_id=policy.id,
            status="applied",
            completed_at=datetime.now(UTC),
            decision_json={"fulfillment_mode": "preorder"},
        ))
        db_session.commit()

        with db_session.no_autoflush:
            assert schedule_due_scans(
                db_session, workspace_id=1, priority_active=priority_active,
            ) == 1
        db_session.commit()

        queued = db_session.scalars(select(FastDumpingJob).where(
            FastDumpingJob.product_id == product.id,
            FastDumpingJob.status == "queued_scan",
        )).all()
        assert len(queued) == 1
        assert queued[0].id == state.active_job_id
        assert queued[0].reason == "inventory_priority:recover_existing_fifo"


def test_confirmed_inventory_keeps_regular_schedule(db_session):
    from backend.app.fast_dumping_service import schedule_due_scans
    product, batch, policy, state = _seed_fast_product(db_session, quantity=16)
    with workspace_context(1):
        state.inventory_on_hand = 16
        state.next_scan_at = datetime.now(UTC) + timedelta(hours=1)
        db_session.add(FastDumpingJob(workspace_id=1, product_id=product.id,
            policy_id=policy.id, status="applied", completed_at=datetime.now(UTC),
            decision_json={"fulfillment_mode": "inventory", "stock_count": 16}))
        db_session.commit()
        assert schedule_due_scans(db_session, workspace_id=1) == 0
        assert state.active_job_id is None


def test_inventory_arrival_claims_before_older_price_job(db_session):
    from backend.app.fast_dumping_xml_guard import _sync_product_inventory_to_feed
    product, batch, policy, state = _seed_fast_product(db_session, quantity=16)
    with workspace_context(1):
        old = FastDumpingJob(workspace_id=1, product_id=product.id, policy_id=policy.id,
                             status="queued_apply", reason="old-price")
        db_session.add(old)
        state.inventory_on_hand = 0
        state.source_kind = "supplier"
        state.last_applied_at = datetime.now(UTC)
        state.next_scan_at = datetime.now(UTC) + timedelta(hours=1)
        db_session.flush()
        _sync_product_inventory_to_feed(db_session, product_id=product.id, reason="arrival")
        priority_id = state.active_job_id
        db_session.commit()
    claimed = _claim(db_session, 1)
    assert claimed.id == priority_id
    assert claimed.id != old.id
    assert claimed.reason.startswith("inventory_priority:")


def test_arrival_waits_for_inflight_operation_then_queues_priority_scan(db_session):
    from backend.app.fast_dumping_xml_guard import _sync_product_inventory_to_feed, _resume_inventory_transition
    product, batch, policy, state = _seed_fast_product(db_session, quantity=16)
    with workspace_context(1):
        old = FastDumpingJob(workspace_id=1, product_id=product.id, policy_id=policy.id,
            status="leased_apply", reason="preorder", decision_json={"fulfillment_mode": "preorder"})
        db_session.add(old)
        db_session.flush()
        state.active_job_id = old.id
        state.inventory_on_hand = 0
        state.source_kind = "supplier"
        _sync_product_inventory_to_feed(db_session, product_id=product.id, reason="arrival")
        assert state.active_job_id == old.id
        assert old.status == "leased_apply"
        _resume_inventory_transition(db_session, old.id, 1)
        assert state.active_job_id == old.id
        old.status = "applied"
        state.active_job_id = None
        _resume_inventory_transition(db_session, old.id, 1)
        fresh = db_session.get(FastDumpingJob, state.active_job_id)
        assert fresh.id != old.id
        assert fresh.reason.startswith("inventory_priority:")


@pytest.mark.parametrize("change", [None, "empty", "floor", "paused", "cooldown"])
def test_inventory_transition_retries_until_kaspi_confirmed_even_with_same_desired_stock(db_session, change):
    product, batch, policy, state = _seed_fast_product(db_session, quantity=5)
    with workspace_context(1):
        state.desired_stock_count = 5  # Same as virtual preorder stock.
        old = FastDumpingJob(workspace_id=1, product_id=product.id, policy_id=policy.id,
            status="applied", reason="prior-preorder", state_version=0,
            decision_json={"fulfillment_mode": "preorder", "stock_count": 5,
                           "preorder_days": 8, "target_price_kzt": "20000"},
            completed_at=datetime.now(UTC) - timedelta(hours=8))
        db_session.add(old)
        db_session.commit()
        # Simulate an intervening scan that already stored desired FIFO=5.
        job, _ = queue_scan(db_session, policy=policy, workspace_id=1, reason="retry")
        db_session.commit()
    leased = _claim(db_session, 1)
    with workspace_context(1):
        result = complete_scan(db_session, workspace_id=1, job_id=job.id,
            agent_id="fast-agent", lease_token=leased.lease_token, succeeded=True,
            market_payload=_market(own="20000", competitor="20010"))
        db_session.commit()
    assert result["queued_apply"] is True
    assert job.decision_json["inventory_sync_only"] is True
    leased = _claim(db_session, 1)
    with workspace_context(1):
        if change == "empty":
            batch.quantity_remaining = 0
        elif change == "floor":
            batch.unit_cost = Decimal("30000")
        elif change == "paused":
            state.automatic_writes_paused = True
        elif change == "cooldown":
            state.last_applied_at = datetime.now(UTC)
        db_session.flush()
        prepared = prepare_apply(db_session, workspace_id=1, job_id=job.id,
            agent_id="fast-agent", lease_token=leased.lease_token)
        if change is not None and change != "cooldown":
            assert prepared["ready"] is False
            return
        assert prepared["ready"] is True
        assert prepared["stock_count"] == 5
        assert prepared["preorder_days"] == 0
        assert Decimal(prepared["target_price_kzt"]) == Decimal("20000")
        complete_apply(db_session, workspace_id=1, job_id=job.id,
            agent_id="fast-agent", lease_token=leased.lease_token,
            write_payload={"accepted": True, "verified": True,
                           "observed_own_price_kzt": "20000"})
        db_session.commit()
        job2, _ = queue_scan(db_session, policy=policy, workspace_id=1, reason="after-confirmation")
        db_session.commit()
    leased = _claim(db_session, 1)
    with workspace_context(1):
        result = complete_scan(db_session, workspace_id=1, job_id=job2.id,
            agent_id="fast-agent", lease_token=leased.lease_token, succeeded=True,
            market_payload=_market(own="20000", competitor="20010"))
    assert result["queued_apply"] is False


@pytest.mark.parametrize("allow_price_raise", [False, True])
def test_fifo_recovery_uses_the_regular_price_decision_below_floor(db_session, allow_price_raise):
    product, batch, policy, state = _seed_fast_product(db_session, quantity=5)
    with workspace_context(1):
        policy.allow_price_raise = allow_price_raise
        state.inventory_on_hand = 5
        state.desired_stock_count = 5
        db_session.add(FastDumpingJob(
            workspace_id=1,
            product_id=product.id,
            policy_id=policy.id,
            status="applied",
            completed_at=datetime.now(UTC) - timedelta(hours=8),
            decision_json={"fulfillment_mode": "preorder", "stock_count": 5},
        ))
        db_session.commit()
        assert schedule_due_scans(db_session, workspace_id=1) == 1
        db_session.commit()

    leased = _claim(db_session, 1)
    with workspace_context(1):
        result = complete_scan(
            db_session,
            workspace_id=1,
            job_id=leased.id,
            agent_id="fast-agent",
            lease_token=leased.lease_token,
            succeeded=True,
            market_payload=_market(own="9000", competitor="20000"),
        )
        db_session.commit()
        assert result["queued_apply"] is allow_price_raise
        assert not leased.decision_json.get("inventory_sync_only")
        assert Decimal("9000") < state.safe_floor_kzt
        if allow_price_raise:
            assert leased.decision_json["fulfillment_mode"] == "inventory"
            assert leased.decision_json["stock_count"] == 5
            assert Decimal(leased.decision_json["target_price_kzt"]) >= state.safe_floor_kzt
        else:
            assert state.next_scan_at > state.last_scanned_at
            assert state.active_job_id is None

    if allow_price_raise:
        leased = _claim(db_session, 1)
        with workspace_context(1):
            prepared = prepare_apply(
                db_session,
                workspace_id=1,
                job_id=leased.id,
                agent_id="fast-agent",
                lease_token=leased.lease_token,
            )
            assert prepared["ready"] is True
            assert prepared["preorder_days"] == 0
            assert Decimal(prepared["target_price_kzt"]) >= state.safe_floor_kzt


def test_scanner_falls_back_to_utc_plus_five_without_tzdata(monkeypatch) -> None:
    def missing_zone(_name: str):
        from zoneinfo import ZoneInfoNotFoundError

        raise ZoneInfoNotFoundError("tzdata is unavailable")

    monkeypatch.setattr(
        "tools.kaspi_fast_dumping_scanner.ZoneInfo",
        missing_zone,
    )

    fallback = _kaspi_timezone()

    assert fallback.utcoffset(None) == timedelta(hours=5)
    assert datetime(2026, 8, 19, 20, tzinfo=UTC).astimezone(fallback).date() == date(
        2026, 8, 20
    )


def test_scanner_recognizes_nested_merchant_uid_and_safe_sku_fallback() -> None:
    nested = {"merchant": {"merchantUid": "  BAR-WORK  "}, "merchantSku": "SKU-1"}
    assert _merchant_id(nested) == "BAR-WORK"
    assert _own_match(
        nested,
        own_merchant_id="bar-work",
        own_merchant_sku="SKU-1",
    ) == "merchant_uid"

    missing_uid = {"merchantSKU": "SKU-1"}
    assert _own_match(
        missing_uid,
        own_merchant_id="bar-work",
        own_merchant_sku="SKU-1",
    ) == "merchant_sku"

    assert _own_match(
        {},
        own_merchant_id="",
        own_merchant_sku=None,
    ) is None

    conflicting_uid = {"merchantId": "competitor", "merchantSku": "SKU-1"}
    assert _own_match(
        conflicting_uid,
        own_merchant_id="bar-work",
        own_merchant_sku="SKU-1",
    ) is None


def test_scanner_recognizes_another_configured_workspace_as_owned_peer() -> None:
    by_uid = {"merchantUid": "leo-merchant", "merchantName": "LeoXpress"}
    by_name = {"merchantUid": "legacy-alias", "merchantName": "BARWORK"}

    assert _owned_peer_match(
        by_uid,
        own_merchant_id="barwork-merchant",
        owned_merchant_ids=["barwork-merchant", "leo-merchant"],
        owned_merchant_names=["BARWORK", "LeoXpress"],
    ) == "merchant_uid"
    assert _owned_peer_match(
        by_name,
        own_merchant_id="leo-merchant",
        owned_merchant_ids=["leo-merchant"],
        owned_merchant_names=["BARWORK", "LeoXpress"],
    ) == "merchant_name"
    assert _owned_peer_match(
        {"merchantUid": "vitami", "merchantName": "vitami.kz"},
        own_merchant_id="leo-merchant",
        owned_merchant_ids=["barwork-merchant", "leo-merchant"],
        owned_merchant_names=["BARWORK", "LeoXpress"],
    ) is None


def test_crm_reclassifies_owned_peer_from_legacy_agent_payload() -> None:
    market = normalize_market_snapshot(
        {
            "offers": [
                {
                    "merchant_id": "merchant-leoxpress",
                    "merchant_name": "LeoXpress",
                    "is_own": False,
                    "price_kzt": "8399",
                    "used_for_dumping": True,
                }
            ]
        },
        owned_merchant_ids=["merchant-barwork", "merchant-leoxpress"],
        owned_merchant_names=["BARWORK", "LeoXpress"],
    )

    offer = market["offers"][0]
    assert offer["is_owned_group"] is True
    assert offer["is_owned_peer"] is True
    assert offer["owned_peer_match"] == "crm_identity"
    assert offer["used_for_dumping"] is False


def _owned_market(*, peer: str) -> list[dict]:
    return [
        {
            "merchant_id": "barwork",
            "merchant_name": "BARWORK",
            "is_own": True,
            "is_owned_group": True,
            "price_kzt": "8200",
        },
        {
            "merchant_id": "leoxpress",
            "merchant_name": "LeoXpress",
            "is_owned_peer": True,
            "is_owned_group": True,
            "price_kzt": peer,
        },
        {
            "merchant_id": "vitami",
            "merchant_name": "vitami.kz",
            "price_kzt": "8400",
            "used_for_dumping": True,
        },
    ]


def test_owned_shops_undercut_only_inside_the_cooperative_band() -> None:
    decision = decide_fast_price(
        own_price_kzt=Decimal("8201"),
        competitor_price_kzt=Decimal("8400"),
        safe_floor_kzt=Decimal("7000"),
        undercut_step_kzt=Decimal("1"),
        allow_price_raise=True,
        max_undercut_gap_percent=Decimal("35"),
        market_offers=_owned_market(peer="8200"),
        owned_price_band_kzt=200,
    )

    assert decision.status == "owned_group_band"
    assert decision.competitor_price_kzt == Decimal("8200.00")
    assert decision.target_price_kzt == Decimal("8199.00")
    assert "граница возврата: 8200.00" in decision.reason


def test_owned_shop_band_limits_logistics_jump_to_one_final_step() -> None:
    offers = _owned_market(peer="3200")
    offers[-1]["price_kzt"] = "3400"
    decision = decide_fast_price(
        own_price_kzt=Decimal("3201"),
        competitor_price_kzt=Decimal("3400"),
        safe_floor_kzt=Decimal("2500"),
        undercut_step_kzt=Decimal("1"),
        allow_price_raise=True,
        max_undercut_gap_percent=Decimal("35"),
        market_offers=offers,
        owned_price_band_kzt=200,
    )

    assert decision.status == "owned_group_band"
    assert decision.target_price_kzt == Decimal("3199.00")
    assert "Логистический скачок ограничен" in decision.reason


def test_owned_shops_reset_together_after_crossing_the_band() -> None:
    decision = decide_fast_price(
        own_price_kzt=Decimal("8200"),
        competitor_price_kzt=Decimal("8400"),
        safe_floor_kzt=Decimal("7000"),
        undercut_step_kzt=Decimal("1"),
        allow_price_raise=True,
        max_undercut_gap_percent=Decimal("35"),
        market_offers=_owned_market(peer="8199"),
        owned_price_band_kzt=200,
    )

    assert decision.status == "owned_group_reset"
    assert decision.target_price_kzt == Decimal("8400.00")
    assert decision.write_allowed is True


def test_owned_shop_reset_uses_real_external_anchor_despite_delivery_premium() -> None:
    offers = _owned_market(peer="8199")
    offers[-1].update(
        {
            "delivery_gap_days": 5,
            "price_gap_kzt": "-200",
            "decision_reason": "Исключён по преимуществу доставки",
        }
    )
    decision = decide_fast_price(
        own_price_kzt=Decimal("8200"),
        competitor_price_kzt=None,
        safe_floor_kzt=Decimal("7000"),
        undercut_step_kzt=Decimal("1"),
        allow_price_raise=True,
        max_undercut_gap_percent=Decimal("35"),
        market_offers=offers,
        delivery_price_premium_kzt=500,
        delivery_advantage_days=3,
        page_visible_price_kzt=Decimal("8199"),
        owned_price_band_kzt=200,
    )

    assert decision.status == "owned_group_reset"
    assert decision.target_price_kzt == Decimal("8400.00")


def test_external_price_pressure_moves_anchor_and_keeps_ordinary_dumping() -> None:
    offers = _owned_market(peer="8199")
    offers[-1]["price_kzt"] = "8198"
    decision = decide_fast_price(
        own_price_kzt=Decimal("8200"),
        competitor_price_kzt=Decimal("8198"),
        safe_floor_kzt=Decimal("7000"),
        undercut_step_kzt=Decimal("1"),
        allow_price_raise=True,
        max_undercut_gap_percent=Decimal("35"),
        market_offers=offers,
        owned_price_band_kzt=200,
    )

    assert decision.status == "ready"
    assert decision.competitor_price_kzt == Decimal("8198.00")
    assert decision.target_price_kzt == Decimal("8197.00")
    assert "Внешний продавец остаётся" in decision.reason


def test_owned_shops_keep_dumping_without_an_external_seller() -> None:
    offers = _owned_market(peer="8199")[:-1]
    decision = decide_fast_price(
        own_price_kzt=Decimal("8200"),
        competitor_price_kzt=None,
        safe_floor_kzt=Decimal("7000"),
        undercut_step_kzt=Decimal("1"),
        allow_price_raise=True,
        max_undercut_gap_percent=Decimal("35"),
        market_offers=offers,
        owned_price_band_kzt=200,
    )

    assert decision.status == "owned_group_band"
    assert decision.target_price_kzt == Decimal("8198.00")
    assert decision.write_allowed is True
    assert "Старт цикла: 8200.00" in decision.reason


def test_owned_shops_reset_to_saved_start_without_an_external_seller() -> None:
    offers = _owned_market(peer="8199")[:-1]
    decision = decide_fast_price(
        own_price_kzt=Decimal("8200"),
        competitor_price_kzt=None,
        safe_floor_kzt=Decimal("7000"),
        undercut_step_kzt=Decimal("1"),
        allow_price_raise=False,
        max_undercut_gap_percent=Decimal("35"),
        market_offers=offers,
        owned_price_band_kzt=200,
        owned_cycle_anchor_price_kzt=Decimal("8400"),
    )

    assert decision.status == "owned_group_reset"
    assert decision.target_price_kzt == Decimal("8400.00")
    assert decision.write_allowed is True
    assert "сохранённому старту цикла" in decision.reason


def test_owned_cycle_anchor_survives_when_external_seller_disappears() -> None:
    state = FastDumpingState(
        workspace_id=1,
        policy_id=1,
        product_id=1,
        own_price_kzt=Decimal("8200"),
        page_visible_price_kzt=Decimal("8199"),
        offers_json=_owned_market(peer="8199"),
    )

    _refresh_owned_cycle_anchor(state)
    assert state.owned_cycle_anchor_price_kzt == Decimal("8400.00")

    state.offers_json = _owned_market(peer="8198")[:-1]
    state.own_price_kzt = Decimal("8199")
    _refresh_owned_cycle_anchor(state)

    assert state.owned_cycle_anchor_price_kzt == Decimal("8400.00")

def test_scanner_normalizes_real_kaspi_delivery_date_and_ignores_pickup_steps() -> None:
    today = date(2026, 8, 13)

    assert _delivery_days(
        {
            "delivery": "2026-08-15T18:00:00.000+00:00",
            "deliveryMovedBySlot": False,
            "kdPickupDate": "2026-08-14T15:00:00.000+00:00",
            "kaspiDelivery": True,
        },
        today=today,
    ) == 2
    assert _delivery_days(
        {
            "deliverySteps": {"PO": "2026-08-15T19:00:00.000+00:00"},
            "kdPickupDate": "2026-08-14T15:00:00.000+00:00",
        },
        today=today,
    ) is None
    assert _delivery_days({"deliveryText": "доставка 5–7 дней"}, today=today) == 5
    timestamp_ms = int(
        datetime(2026, 8, 15, 18, tzinfo=UTC).timestamp() * 1000
    )
    assert _delivery_days({"delivery": timestamp_ms}, today=today) == 2
    assert _delivery_days({"delivery": str(timestamp_ms)}, today=today) == 2


def test_scanner_skips_slightly_cheaper_slow_offer_for_faster_delivery() -> None:
    today = date(2026, 8, 13)
    own = {
        "price": "20000",
        "delivery": "2026-08-13T19:00:00.000+00:00",
    }
    slow_cheaper = {
        "price": "19500",
        "delivery": "2026-08-18T19:00:00.000+00:00",
    }
    acceptable = {
        "price": "19700",
        "delivery": "2026-08-15T19:00:00.000+00:00",
    }

    selected, assessments = _select_delivery_aware_competitor(
        own,
        [slow_cheaper, acceptable],
        max_price_premium_kzt=500,
        min_delivery_advantage_days=5,
        today=today,
    )

    assert selected is acceptable
    assert assessments[id(slow_cheaper)].ignored is True
    assert assessments[id(slow_cheaper)].price_gap_kzt == Decimal("500")
    assert assessments[id(slow_cheaper)].delivery_gap_days == 5
    assert "Исключён из ценового ориентира" in assessments[id(slow_cheaper)].reason
    assert assessments[id(acceptable)].ignored is False
    assert "быстрее только на 2 дн." in assessments[id(acceptable)].reason


def test_delivery_filter_returns_to_second_place_after_undercutting_slow_offer() -> None:
    today = date(2026, 8, 18)
    own = {"price": "8532", "delivery": "2026-08-19T18:00:00+00:00"}
    zecar = {"price": "8533", "delivery": "2026-08-28T18:00:00+00:00"}
    dmg = {"price": "8538", "delivery": "2026-08-19T18:00:00+00:00"}

    selected, assessments = _select_delivery_aware_competitor(
        own,
        [zecar, dmg],
        max_price_premium_kzt=500,
        min_delivery_advantage_days=5,
        today=today,
    )
    decision = decide_fast_price(
        own_price_kzt=Decimal("8532"),
        competitor_price_kzt=Decimal(str(selected["price"])),
        safe_floor_kzt=Decimal("5000"),
        undercut_step_kzt=Decimal("1"),
        allow_price_raise=True,
        max_undercut_gap_percent=Decimal("35"),
    )

    assert assessments[id(zecar)].ignored is True
    assert assessments[id(zecar)].price_gap_kzt == Decimal("-1")
    assert assessments[id(zecar)].delivery_gap_days == 9
    assert selected is dmg
    assert decision.target_price_kzt == Decimal("8537.00")


def test_delivery_filter_matches_august_19_suprenamin_market() -> None:
    today = date(2026, 8, 19)
    own = {"price": "8421", "delivery": "2026-08-20T18:00:00+00:00"}
    zecar = {"price": "8422", "delivery": "2026-08-29T18:00:00+00:00"}
    dmg = {"price": "8454", "delivery": "2026-08-20T18:00:00+00:00"}

    selected, assessments = _select_delivery_aware_competitor(
        own,
        [zecar, dmg],
        max_price_premium_kzt=500,
        min_delivery_advantage_days=3,
        today=today,
    )
    decision = decide_fast_price(
        own_price_kzt=Decimal("8421"),
        competitor_price_kzt=Decimal(str(selected["price"])),
        safe_floor_kzt=Decimal("8262"),
        undercut_step_kzt=Decimal("1"),
        allow_price_raise=True,
        max_undercut_gap_percent=Decimal("35"),
    )

    assert assessments[id(zecar)].ignored is True
    assert assessments[id(zecar)].delivery_gap_days == 9
    assert selected is dmg
    assert decision.target_price_kzt == Decimal("8453.00")


def test_delivery_rebound_stays_below_slow_offer_premium_ceiling() -> None:
    today = date(2026, 8, 18)
    own = {"price": "10000", "delivery": "2026-08-19T18:00:00+00:00"}
    slow_nearby = {"price": "10001", "delivery": "2026-08-28T18:00:00+00:00"}
    fast_but_too_expensive = {
        "price": "11000",
        "delivery": "2026-08-19T18:00:00+00:00",
    }

    selected, assessments = _select_delivery_aware_competitor(
        own,
        [slow_nearby, fast_but_too_expensive],
        max_price_premium_kzt=500,
        min_delivery_advantage_days=5,
        today=today,
    )

    assert assessments[id(slow_nearby)].ignored is True
    assert selected is None


def test_scanner_keeps_competitor_when_threshold_or_delivery_is_unknown() -> None:
    today = date(2026, 8, 13)
    own = {"price": "20000", "delivery": "2026-08-13T19:00:00+00:00"}
    too_cheap = {"price": "19499", "delivery": "2026-08-20T19:00:00+00:00"}
    unknown_delivery = {"price": "19500", "kaspiDelivery": True}

    selected, assessments = _select_delivery_aware_competitor(
        own,
        [too_cheap, unknown_delivery],
        max_price_premium_kzt=500,
        min_delivery_advantage_days=5,
        today=today,
    )

    assert selected is too_cheap
    assert assessments[id(too_cheap)].ignored is False
    assert "превышает допустимую доплату" in assessments[id(too_cheap)].reason
    assert assessments[id(unknown_delivery)].ignored is False
    assert "срок доставки конкурента не распознан" in assessments[id(unknown_delivery)].reason


def test_delivery_filter_never_raises_price_above_the_protected_premium() -> None:
    today = date(2026, 8, 13)
    own = {"price": "20000", "delivery": "2026-08-13T19:00:00+00:00"}
    slow_cheaper = {"price": "19500", "delivery": "2026-08-18T19:00:00+00:00"}
    expensive = {"price": "22000", "delivery": "2026-08-14T19:00:00+00:00"}

    selected, assessments = _select_delivery_aware_competitor(
        own,
        [slow_cheaper, expensive],
        max_price_premium_kzt=500,
        min_delivery_advantage_days=5,
        today=today,
    )

    assert assessments[id(slow_cheaper)].ignored is True
    assert assessments[id(expensive)].ignored is False
    assert selected is None


def _seed_fast_product(db_session, *, workspace_id: int = 1, quantity: int = 4, suffix: str = ""):
    with workspace_context(workspace_id):
        product = Product(
            kaspi_product_id=f"fast-product-{workspace_id}{suffix}",
            merchant_sku=f"fast-product-{workspace_id}{suffix}_merchant-sku",
            name=f"Fast product {workspace_id}",
            brand="LEO",
            status="active",
            sale_enabled=True,
        )
        db_session.add(product)
        db_session.flush()
        batch = InventoryBatch(
            product_id=product.id,
            received_at=datetime.now(UTC),
            quantity_received=quantity,
            quantity_remaining=quantity,
            unit_cost=Decimal("10000"),
            source_name=f"Warehouse {workspace_id}",
        )
        policy = FastDumpingPolicy(
            product_id=product.id,
            enabled=True,
            minimum_profit_kzt=Decimal("1000"),
            undercut_step_kzt=10,
            allow_price_raise=True,
            max_undercut_gap_percent=Decimal("35"),
            scan_interval_seconds=600,
            city_id="196220100",
            zone_id="Magnum_ZONE1",
        )
        db_session.add_all((batch, policy))
        db_session.flush()
        state = ensure_state(
            db_session,
            policy=policy,
            workspace_id=workspace_id,
        )
        db_session.commit()
        return product, batch, policy, state


def _market(*, own: str, competitor: str, context_ok: bool = True) -> dict:
    return {
        "product_name": "Fast product model",
        "product_brand": "LEO",
        "own_price_kzt": own,
        "competitor_price_kzt": competitor,
        "competitor_name": "Competitor",
        "own_position": 2,
        "seller_count": 5,
        "product_url": "https://kaspi.kz/shop/p/fast-product-123/",
        "offers": [
            {
                "merchant_id": "own",
                "merchant_name": "BARWORK",
                "is_own": True,
                "price_kzt": own,
                "used_for_dumping": False,
            },
            {
                "merchant_id": "external",
                "merchant_name": "Competitor",
                "is_own": False,
                "price_kzt": competitor,
                "used_for_dumping": True,
            },
        ],
        "page_visible_price_kzt": competitor,
        "market_context_ok": context_ok,
        "market_context_reason": "confirmed" if context_ok else "mismatch",
    }


def _claim(db_session, workspace_id: int, agent_id: str = "fast-agent"):
    db_session.info["include_all_workspaces"] = True
    try:
        with workspace_context(workspace_id):
            job = claim_job(
                db_session,
                workspace_id=workspace_id,
                agent_id=agent_id,
            )
            db_session.commit()
            return job
    finally:
        db_session.info.pop("include_all_workspaces", None)


def test_fast_price_keeps_crm_floor_and_lab_safety_guards() -> None:
    ready = decide_fast_price(
        own_price_kzt=Decimal("20000"),
        competitor_price_kzt=Decimal("19800"),
        safe_floor_kzt=Decimal("17000"),
        undercut_step_kzt=Decimal("10"),
        allow_price_raise=True,
        max_undercut_gap_percent=Decimal("35"),
    )
    limited = decide_fast_price(
        own_price_kzt=Decimal("17000"),
        competitor_price_kzt=Decimal("16900"),
        safe_floor_kzt=Decimal("17000"),
        undercut_step_kzt=Decimal("10"),
        allow_price_raise=True,
        max_undercut_gap_percent=Decimal("35"),
    )
    anomaly = decide_fast_price(
        own_price_kzt=Decimal("19800"),
        competitor_price_kzt=Decimal("9900"),
        safe_floor_kzt=Decimal("9000"),
        undercut_step_kzt=Decimal("10"),
        allow_price_raise=True,
        max_undercut_gap_percent=Decimal("35"),
    )

    assert ready.target_price_kzt == Decimal("19790.00")
    assert limited.status == "floor_limited"
    assert limited.target_price_kzt == Decimal("17000.00")
    assert anomaly.status == "price_anomaly"
    assert anomaly.write_allowed is False


def test_fast_dumping_full_scan_prepare_apply_cycle(db_session) -> None:
    product, _batch, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        job, created = queue_scan(
            db_session,
            policy=policy,
            workspace_id=1,
            reason="test",
        )
        db_session.commit()
    assert created is True

    leased_scan = _claim(db_session, 1)
    assert leased_scan.id == job.id
    assert leased_scan.status == "leased_scan"
    with workspace_context(1):
        claimed_payload = serialize_claimed_job(
            db_session,
            job=leased_scan,
            workspace_id=1,
        )
    assert claimed_payload["delivery_price_premium_kzt"] == 500
    assert claimed_payload["delivery_advantage_days"] == 3
    assert claimed_payload["owned_price_band_kzt"] == 200
    with workspace_context(1):
        result = complete_scan(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased_scan.lease_token,
            succeeded=True,
            market_payload=_market(own="20000", competitor="19800"),
        )
        db_session.commit()
    assert result["queued_apply"] is True

    leased_apply = _claim(db_session, 1)
    assert leased_apply.status == "leased_apply"
    with workspace_context(1):
        prepared = prepare_apply(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased_apply.lease_token,
        )
        db_session.commit()
    assert prepared["ready"] is True
    assert prepared["stock_count"] == 4
    assert prepared["sku"] == product.merchant_sku

    with workspace_context(1):
        completed = complete_apply(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased_apply.lease_token,
            write_payload={
                "accepted": True,
                "verified": True,
                "status_code": 200,
                "operation_id": "operation-1",
                "latency_seconds": 6,
                "observed_own_price_kzt": prepared["target_price_kzt"],
            },
        )
        db_session.commit()
    db_session.refresh(state)
    assert completed == {"status": "applied", "verified": True}
    assert state.active_job_id is None
    assert state.last_operation_id == "operation-1"
    assert state.inventory_on_hand == 4


def test_fast_agent_claim_includes_all_active_owned_shop_identities(db_session) -> None:
    db_session.info["include_all_workspaces"] = True
    try:
        for workspace_id, name, merchant_uid in (
            (1, "BARWORK", "merchant-barwork"),
            (3, "LeoXpress", "merchant-leoxpress"),
        ):
            workspace = Workspace(
                id=workspace_id,
                name=name,
                slug=name.casefold(),
                is_active=True,
            )
            account = MarketplaceAccount(
                workspace_id=workspace_id,
                provider="kaspi",
                external_account_id=merchant_uid,
                display_name=name,
                timezone="Asia/Almaty",
            )
            db_session.add_all((workspace, account))
            db_session.flush()
            db_session.add(
                KaspiAccountCredential(
                    workspace_id=workspace_id,
                    marketplace_account_id=account.id,
                    partner_id=merchant_uid,
                    api_token_encrypted="not-needed-for-claim-contract",
                )
            )
        db_session.commit()
    finally:
        db_session.info.pop("include_all_workspaces", None)

    _product, _batch, policy, _state = _seed_fast_product(db_session)
    with workspace_context(1):
        job, _created = queue_scan(
            db_session,
            policy=policy,
            workspace_id=1,
            reason="owned_group_contract",
        )
        db_session.commit()
    leased = _claim(db_session, 1)
    assert leased.id == job.id

    db_session.info["include_all_workspaces"] = True
    try:
        payload = serialize_claimed_job(
            db_session,
            job=leased,
            workspace_id=1,
        )
    finally:
        db_session.info.pop("include_all_workspaces", None)

    assert payload["owned_merchant_ids"] == [
        "merchant-barwork",
        "merchant-leoxpress",
    ]
    assert payload["owned_merchant_names"] == ["BARWORK", "LeoXpress"]


def test_fast_dumping_cancels_stale_stock_before_write(db_session) -> None:
    _product, batch, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        job, _ = queue_scan(
            db_session,
            policy=policy,
            workspace_id=1,
            reason="test",
        )
        db_session.commit()
    leased_scan = _claim(db_session, 1)
    with workspace_context(1):
        complete_scan(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased_scan.lease_token,
            succeeded=True,
            market_payload=_market(own="20000", competitor="19800"),
        )
        db_session.commit()
    leased_apply = _claim(db_session, 1)
    batch.quantity_remaining = 3
    db_session.commit()

    with workspace_context(1):
        prepared = prepare_apply(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased_apply.lease_token,
        )
        db_session.commit()
    db_session.refresh(state)
    assert prepared["ready"] is False
    assert prepared["stale"] is True
    assert state.active_job_id is None
    assert state.inventory_on_hand == 3


def test_accepted_write_is_verified_once_after_configured_interval(db_session) -> None:
    _product, _batch, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        job, _ = queue_scan(
            db_session,
            policy=policy,
            workspace_id=1,
            reason="test",
        )
        db_session.commit()
    leased_scan = _claim(db_session, 1)
    with workspace_context(1):
        complete_scan(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased_scan.lease_token,
            succeeded=True,
            market_payload=_market(own="20000", competitor="19800"),
        )
        db_session.commit()
    leased_apply = _claim(db_session, 1)
    with workspace_context(1):
        prepared = prepare_apply(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased_apply.lease_token,
        )
        assert prepared["ready"]
        completed = complete_apply(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased_apply.lease_token,
            write_payload={
                "accepted": True,
                "verified": False,
                "status_code": 200,
                "operation_id": "unknown-operation",
                "latency_seconds": 120,
            },
        )
        db_session.commit()
    db_session.refresh(state)
    db_session.refresh(job)
    assert completed["verification_scheduled"] is True
    assert state.status == "verifying"
    assert state.automatic_writes_paused is False
    assert state.active_job_id == job.id
    assert job.status == "queued_verify"
    assert job.not_before_at is not None
    assert job.not_before_at >= state.last_applied_at + timedelta(seconds=600)

    assert _claim(db_session, 1) is None

    job.not_before_at = datetime.now(UTC) - timedelta(seconds=1)
    db_session.commit()
    leased_verify = _claim(db_session, 1)
    assert leased_verify.status == "leased_verify"
    with workspace_context(1):
        verified = complete_verification(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased_verify.lease_token,
            observed_own_price_kzt=prepared["target_price_kzt"],
        )
        db_session.commit()
    db_session.refresh(state)
    assert verified == {"status": "applied", "verified": True}
    assert state.active_job_id is None
    assert state.automatic_writes_paused is False


def test_failed_delayed_verification_schedules_fresh_scan_without_latch(db_session) -> None:
    _product, _batch, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        job, _ = queue_scan(
            db_session,
            policy=policy,
            workspace_id=1,
            reason="test",
        )
        db_session.commit()
    leased_scan = _claim(db_session, 1)
    with workspace_context(1):
        complete_scan(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased_scan.lease_token,
            succeeded=True,
            market_payload=_market(own="20000", competitor="19800"),
        )
        db_session.commit()
    leased_apply = _claim(db_session, 1)
    with workspace_context(1):
        prepared = prepare_apply(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased_apply.lease_token,
        )
        complete_apply(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased_apply.lease_token,
            write_payload={
                "accepted": True,
                "verified": False,
                "status_code": 200,
                "operation_id": "unknown-operation",
            },
        )
        db_session.commit()
    job.not_before_at = datetime.now(UTC) - timedelta(seconds=1)
    db_session.commit()
    leased_verify = _claim(db_session, 1)
    with workspace_context(1):
        result = complete_verification(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased_verify.lease_token,
            observed_own_price_kzt="20000",
        )
        db_session.commit()
    db_session.refresh(state)
    db_session.refresh(job)
    assert result["status"] == "verification_retry"
    assert result["verified"] is False
    assert job.status == "verification_missed"
    assert state.status == "verification_retry"
    assert state.own_price_kzt == Decimal("20000")
    assert state.automatic_writes_paused is False
    assert state.pause_reason is None
    assert state.next_scan_at is not None
    assert result["retry_at"] >= datetime.now(UTC) + timedelta(seconds=590)


def test_expired_verification_lease_schedules_fresh_scan_without_latch(db_session) -> None:
    product, _batch, policy, state = _seed_fast_product(db_session)
    job = FastDumpingJob(
        workspace_id=1,
        policy_id=policy.id,
        product_id=product.id,
        status="leased_verify",
        agent_id="fast-agent",
        lease_token="expired-verification-token",
        lease_until=datetime.now(UTC) - timedelta(seconds=1),
    )
    db_session.add(job)
    db_session.flush()
    state.active_job_id = job.id
    db_session.commit()

    checked_at = datetime.now(UTC)
    db_session.info["include_all_workspaces"] = True
    try:
        with workspace_context(1):
            recovered = recover_expired_leases(
                db_session,
                workspace_id=1,
                now=checked_at,
            )
            db_session.commit()
    finally:
        db_session.info.pop("include_all_workspaces", None)

    db_session.refresh(job)
    db_session.refresh(state)
    assert recovered == 1
    assert job.status == "verification_failed"
    assert state.status == "verification_retry"
    assert state.automatic_writes_paused is False
    retry_at = state.next_scan_at
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    assert retry_at == checked_at + timedelta(seconds=600)


def test_missing_own_offer_retries_then_reprices_once_visible(db_session) -> None:
    _product, _batch, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        job, _ = queue_scan(
            db_session,
            policy=policy,
            workspace_id=1,
            reason="test",
        )
        db_session.commit()
    leased_scan = _claim(db_session, 1)

    market = _market(own="20000", competitor="19800")
    market["own_price_kzt"] = None
    market["offers"] = [
        offer for offer in market["offers"] if not offer.get("is_own")
    ]
    with workspace_context(1):
        result = complete_scan(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased_scan.lease_token,
            succeeded=True,
            market_payload=market,
        )
        db_session.commit()

    db_session.refresh(state)
    assert result["status"] == "own_offer_missing"
    assert result["queued_apply"] is False
    assert state.automatic_writes_paused is False
    assert state.next_scan_at - state.last_scanned_at == timedelta(seconds=60)
    with workspace_context(1):
        assert schedule_due_scans(db_session, workspace_id=1,
            now=state.next_scan_at.replace(tzinfo=UTC) - timedelta(seconds=1)) == 0
        assert schedule_due_scans(db_session, workspace_id=1,
            now=state.next_scan_at.replace(tzinfo=UTC)) == 1
        db_session.commit()
    retry = _claim(db_session, 1)
    assert retry.reason == "retry_missing_own_offer"
    with workspace_context(1):
        result = complete_scan(db_session, workspace_id=1, job_id=retry.id,
            agent_id="fast-agent", lease_token=retry.lease_token, succeeded=True,
            market_payload=_market(own="20000", competitor="19800"))
        db_session.commit()
    assert result["queued_apply"] is True
    assert state.own_price_kzt == Decimal("20000")


@pytest.mark.parametrize("manually_removed", [False, True])
def test_legacy_missing_own_offer_pause_can_only_retry_existing_sales(db_session, manually_removed):
    product, _, _, state = _seed_fast_product(db_session)
    with workspace_context(1):
        state.status = "own_offer_missing"
        state.automatic_writes_paused = True
        state.pause_reason = "Наша строка продавца не найдена."
        state.inventory_on_hand = 4
        state.next_scan_at = None
        product.sale_enabled = not manually_removed
        product.sale_state_overridden = manually_removed
        db_session.commit()
        assert schedule_due_scans(db_session, workspace_id=1) == int(not manually_removed)
        db_session.commit()
        assert state.automatic_writes_paused is manually_removed
        if not manually_removed:
            job = db_session.get(FastDumpingJob, state.active_job_id)
            assert job.status == "queued_scan"
            assert job.reason == "retry_missing_own_offer"


@pytest.mark.parametrize("future_writes", [False, True])
def test_scan_lane_keeps_reading_without_adding_to_a_stalled_offer_queue(db_session, future_writes):
    from backend.app.fast_dumping_agent_api import FastScanComplete, scan_complete

    now = datetime.now(UTC)
    jobs = []
    for index in range(5):
        _, _, policy, state = _seed_fast_product(db_session, suffix=f"-{index}")
        with workspace_context(1):
            job, _ = queue_scan(db_session, policy=policy, workspace_id=1, reason="test")
            if index < 3:
                job.status = "queued_apply"
                job.market_json = {"own_price_kzt": "20000"}
                job.decision_json = {"target_price_kzt": "19800"}
            elif index == 3:
                job.status = "queued_verify"
            if index < 4:
                job.updated_at = now - timedelta(minutes=10)
                job.not_before_at = now + timedelta(hours=1) if future_writes else None
                state.last_scanned_at = now - timedelta(minutes=10)
            jobs.append(job)
            db_session.commit()

    with workspace_context(1):
        claimed = claim_job(db_session, workspace_id=1, agent_id="scanner",
            queue_lane="scan", maintain_queue=False)
        db_session.commit()
        assert claimed.id == jobs[4].id
        assert claimed.status == "leased_scan"
        assert jobs[3].status == "queued_verify"
        if future_writes:
            assert not claimed.write_json.get("scan_only_offer_backlog")
            return

        assert claimed.write_json["scan_only_offer_backlog"] is True
        result = scan_complete(claimed.id, FastScanComplete(agent_id="scanner", workspace_id=1,
            lease_token=claimed.lease_token, status="succeeded",
            market=_market(own="20000", competitor="19800")), db_session)
        assert result["status"] == "cooldown"
        assert result["queued_apply"] is False
        assert result["decision"]["target_price_kzt"] == "19790.00"
        assert all(job.status == "queued_apply" for job in jobs[:3])


def test_offer_worker_rescans_before_writing_a_stale_price(db_session):
    _, _, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        job, _ = queue_scan(db_session, policy=policy, workspace_id=1, reason="test")
        job.status = "queued_apply"
        job.market_json = {"own_price_kzt": "20000"}
        job.decision_json = {"target_price_kzt": "19790"}
        state.last_scanned_at = datetime.now(UTC) - timedelta(minutes=10)
        db_session.commit()
        rescan = claim_job(db_session, workspace_id=1, agent_id="scanner",
            queue_lane="offer", maintain_queue=False)
        assert rescan.id == job.id
        assert rescan.status == "leased_scan"
        assert rescan.market_json == {}
        assert rescan.decision_json == {}


def test_floor_limited_product_is_exposed_for_inline_threshold_edit(db_session) -> None:
    _product, _batch, policy, state = _seed_fast_product(db_session)
    floor = calculate_safe_floor(
        unit_cost_kzt=Decimal("10000"),
        minimum_profit_kzt=Decimal("1000"),
    )
    with workspace_context(1):
        job, _ = queue_scan(
            db_session,
            policy=policy,
            workspace_id=1,
            reason="test",
        )
        db_session.commit()
    leased = _claim(db_session, 1)
    with workspace_context(1):
        result = complete_scan(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased.lease_token,
            succeeded=True,
            market_payload=_market(
                own=format(floor, "f"),
                competitor=format(floor - Decimal("100"), "f"),
            ),
        )
        db_session.commit()
        payload = list_fast_dumping_products(db_session)
    db_session.refresh(state)
    assert result["status"] == "floor_limited"
    assert state.status == "floor_limited"
    assert payload["summary"]["floor_limited"] == 1
    assert payload["summary"]["attention"] == 0
    assert payload["items"][0]["current_safe_floor_kzt"] == floor
    assert "offers" not in payload["items"][0]["state"]
    assert payload["items"][0]["state"]["offers_count"] == 2
    with workspace_context(1):
        offers = read_fast_dumping_offers(state.product_id, db_session)
    assert len(offers["offers"]) == 2


def test_public_card_price_guard_ignores_installment_fragments() -> None:
    assert _page_visible_price('<meta property="product:price:amount" content="8221">') == Decimal("8221")
    assert _page_visible_price("<div>В рассрочку 2 741 ₸</div>") is None


def test_fast_agent_merchant_uid_must_match_selected_workspace(db_session) -> None:
    db_session.info["include_all_workspaces"] = True
    try:
        workspace = Workspace(id=3, name="LeoXpress", slug="leoxpress", is_active=True)
        account = MarketplaceAccount(
            workspace_id=3,
            provider="kaspi",
            external_account_id="merchant-leo",
            display_name="LeoXpress",
            timezone="Asia/Almaty",
        )
        db_session.add_all((workspace, account))
        db_session.flush()
        db_session.add(
            KaspiAccountCredential(
                workspace_id=3,
                marketplace_account_id=account.id,
                partner_id="merchant-leo",
                api_token_encrypted="not-needed-for-this-contract",
            )
        )
        db_session.commit()

        _validate_workspace_merchant(
            db_session,
            workspace_id=3,
            merchant_uid="merchant-leo",
        )
        try:
            _validate_workspace_merchant(
                db_session,
                workspace_id=3,
                merchant_uid="merchant-barwork",
            )
        except ValueError as exc:
            assert "не совпадает" in str(exc)
        else:
            raise AssertionError("Cross-workspace Merchant UID was accepted")
    finally:
        db_session.info.pop("include_all_workspaces", None)


def test_fast_dumping_list_defers_heavy_offer_diagnostics(db_session) -> None:
    _product, _batch, _policy, state = _seed_fast_product(db_session)
    state.offers_json = [{"merchant_name": "seller", "price_kzt": "10000"}] * 50
    state.offers_count = 50
    db_session.commit()
    statements: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _many) -> None:
        statements.append(statement)

    bind = db_session.get_bind()
    event.listen(bind, "before_cursor_execute", capture)
    try:
        with workspace_context(1):
            payload = list_fast_dumping_products(db_session)
    finally:
        event.remove(bind, "before_cursor_execute", capture)

    assert payload["items"][0]["state"]["offers_count"] == 50
    assert "offers" not in payload["items"][0]["state"]
    state_selects = [sql for sql in statements if "fast_dumping_states" in sql]
    assert state_selects
    assert all("offers_json" not in sql for sql in state_selects)


def test_fast_dumping_accepts_only_configured_safe_intervals() -> None:
    for seconds in (300, 600, 900, 1800, 2100, 3600):
        assert (
            FastDumpingPolicyUpsert(scan_interval_seconds=seconds).scan_interval_seconds
            == seconds
        )
    for unsafe in (10, 1200, 7200):
        try:
            FastDumpingPolicyUpsert(scan_interval_seconds=unsafe)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Unsupported Fast Dumping interval was accepted: {unsafe}")


def test_fast_dumping_defaults_to_safe_kaspi_city() -> None:
    assert FastDumpingPolicyUpsert().city_id == "196220100"
    city_column = FastDumpingPolicy.__table__.c.city_id
    assert city_column.default.arg == "196220100"
    assert "196220100" in str(city_column.server_default.arg)


def test_fast_dumping_validates_delivery_advantage_thresholds() -> None:
    defaults = FastDumpingPolicyUpsert()
    custom = FastDumpingPolicyUpsert(
        delivery_price_premium_kzt=750,
        delivery_advantage_days=7,
    )

    assert defaults.delivery_price_premium_kzt == 500
    assert defaults.delivery_advantage_days == 3
    assert custom.delivery_price_premium_kzt == 750
    assert custom.delivery_advantage_days == 7
    for invalid in (
        {"delivery_price_premium_kzt": -1},
        {"delivery_advantage_days": 0},
        {"delivery_advantage_days": 31},
    ):
        try:
            FastDumpingPolicyUpsert(**invalid)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Unsafe delivery threshold was accepted: {invalid}")


def test_fast_dumping_defaults_owned_shop_corridor_to_two_hundred_tenge() -> None:
    defaults = FastDumpingPolicyUpsert()
    disabled = FastDumpingPolicyUpsert(owned_price_band_kzt=0)

    assert defaults.owned_price_band_kzt == 200
    assert disabled.owned_price_band_kzt == 0
    try:
        FastDumpingPolicyUpsert(owned_price_band_kzt=-1)
    except ValueError:
        pass
    else:
        raise AssertionError("Negative owned-shop corridor was accepted")


def test_delivery_advantage_holds_price_when_all_cheaper_offers_are_slow(db_session) -> None:
    _product, _batch, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        job, _ = queue_scan(
            db_session,
            policy=policy,
            workspace_id=1,
            reason="test",
        )
        db_session.commit()
    leased = _claim(db_session, 1)
    market = _market(own="20000", competitor="19500")
    market["competitor_price_kzt"] = None
    market["competitor_name"] = None
    market["delivery_filtered_count"] = 1
    market["delivery_selection_reason"] = (
        "Цена сохранена: более дешёвый оффер доставляет на 5 дней позже."
    )
    market["offers"][1]["used_for_dumping"] = False
    market["offers"][1]["ignored_reason"] = market["delivery_selection_reason"]

    with workspace_context(1):
        result = complete_scan(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased.lease_token,
            succeeded=True,
            market_payload=market,
        )
        db_session.commit()

    db_session.refresh(state)
    assert result["status"] == "delivery_advantage"
    assert result["queued_apply"] is False
    assert state.target_price_kzt == Decimal("20000")
    assert "5 дней позже" in state.status_reason


def test_recent_price_write_blocks_manual_scan_from_queuing_apply(db_session) -> None:
    _product, _batch, policy, state = _seed_fast_product(db_session)
    state.last_applied_at = datetime.now(UTC)
    db_session.commit()
    with workspace_context(1):
        job, _ = queue_scan(
            db_session,
            policy=policy,
            workspace_id=1,
            reason="manual",
        )
        db_session.commit()
    leased = _claim(db_session, 1)
    with workspace_context(1):
        result = complete_scan(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="fast-agent",
            lease_token=leased.lease_token,
            succeeded=True,
            market_payload=_market(own="20000", competitor="19800"),
        )
        db_session.commit()
    db_session.refresh(state)
    assert result["queued_apply"] is False
    assert result["status"] == "cooldown"
    assert state.status == "cooldown"
    assert state.active_job_id is None
    assert state.next_scan_at >= state.last_applied_at + timedelta(seconds=600)


def test_manual_run_respects_next_scan_deadline(db_session) -> None:
    product, _batch, _policy, state = _seed_fast_product(db_session)
    state.next_scan_at = datetime.now(UTC) + timedelta(minutes=10)
    db_session.commit()
    with workspace_context(1):
        result = run_fast_dumping_now(product.id, db_session)

    assert result["status"] == "cooldown"
    assert result["queued"] is False
    assert state.active_job_id is None


@pytest.mark.parametrize("keep_confirmed", [False, True])
def test_fast_dumping_completed_job_history_is_bounded(db_session, keep_confirmed) -> None:
    product, _batch, policy, state = _seed_fast_product(db_session)
    now = datetime.now(UTC)
    jobs = [
        FastDumpingJob(
            workspace_id=1,
            policy_id=policy.id,
            product_id=product.id,
            status="watching",
            completed_at=now + timedelta(seconds=index),
            market_json={"offers": [{"index": index}]},
        )
        for index in range(15)
    ]
    active = FastDumpingJob(
        workspace_id=1,
        policy_id=policy.id,
        product_id=product.id,
        status="queued_scan",
    )
    if keep_confirmed:
        jobs[0].status = "applied"
    db_session.add_all([*jobs, active])
    db_session.flush()
    state.active_job_id = active.id
    db_session.commit()

    with workspace_context(1):
        removed = prune_fast_dumping_history(
            db_session,
            workspace_id=1,
            per_product_limit=10,
        )
        db_session.commit()

    remaining_completed = db_session.scalars(
        select(FastDumpingJob).where(
            FastDumpingJob.workspace_id == 1,
            FastDumpingJob.product_id == product.id,
            FastDumpingJob.completed_at.is_not(None),
        )
    ).all()
    assert removed == (4 if keep_confirmed else 5)
    assert len(remaining_completed) == (11 if keep_confirmed else 10)
    if keep_confirmed:
        assert jobs[0] in remaining_completed
    assert db_session.get(FastDumpingJob, active.id) is not None


def test_fast_dumping_ui_and_agent_are_separate_from_ordinary_dumping() -> None:
    html = (ROOT / "backend/app/static/fast-dumping.html").read_text(encoding="utf-8")
    javascript = (ROOT / "backend/app/static/fast-dumping.js").read_text(encoding="utf-8")
    agent = (ROOT / "tools/kaspi_fast_dumping_agent.py").read_text(encoding="utf-8")
    ui = (ROOT / "backend/app/ui.py").read_text(encoding="utf-8")
    ordinary = (ROOT / "backend/app/dumping_models.py").read_text(encoding="utf-8")

    assert "/crm/fast-dumping" in html
    assert "Товары, остановленные floor" in html
    assert "Изменить порог" in javascript
    assert "/api/fast-dumping" in javascript
    assert 'value="600"' in html and 'value="300"' in html
    assert all(f'value="{seconds}"' in html for seconds in (900, 1800, 2100, 3600))
    assert "10 минут (рекомендуется)" in html
    assert 'id="city-id" maxlength="32" value="196220100"' in html
    assert 'id="delivery-premium"' in html
    assert 'id="delivery-days"' in html
    assert 'id="owned-price-band"' in html
    assert "Цикл BARWORK ↔ LeoXpress" in html
    assert "работает и когда внешних продавцов нет" in html
    assert "delivery_price_premium_kzt" in javascript
    assert "delivery_advantage_days" in javascript
    assert "owned_price_band_kzt" in javascript
    assert "owned_cycle_anchor_price_kzt" in javascript
    assert 'headers={"Cache-Control": "no-store"}' in ui
    assert "decision_reason" in javascript
    assert 'document.querySelector("#city-id").value = ordinary.policy.city_id' not in javascript
    assert "password_dpapi" in agent and "mc_sid_dpapi" in agent
    assert "fast_dumping" not in ordinary


@pytest.mark.parametrize("error_code", ["kaspi_stock_lower_than_crm", "kaspi_zero_vs_crm_stock", "kaspi_offer_read_failed"])
def test_offer_guard_failure_does_not_immediately_requeue(db_session, error_code):
    from backend.app import fast_dumping_offer_runtime as runtime
    from backend.app.fast_dumping_service import schedule_due_scans
    _product, _batch, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        job, _ = queue_scan(db_session, policy=policy, workspace_id=1, reason="test")
        db_session.commit()
    scan = _claim(db_session, 1)
    with workspace_context(1):
        complete_scan(db_session, workspace_id=1, job_id=job.id, agent_id="fast-agent",
                      lease_token=scan.lease_token, succeeded=True,
                      market_payload=_market(own="20000", competitor="19800"))
        db_session.commit()
    apply = _claim(db_session, 1)
    with workspace_context(1):
        runtime._complete_apply_v2(db_session, workspace_id=1, job_id=job.id,
            agent_id="fast-agent", lease_token=apply.lease_token,
            write_payload={"accepted":False,"verified":False,"error_code":error_code,
                           "error_message":"Offer-state guard refused the write"})
        db_session.commit()
        assert state.status == "verification_retry"
        assert state.last_error_code == error_code
        assert state.active_job_id is None
        assert state.next_scan_at.replace(tzinfo=UTC) >= datetime.now(UTC) + timedelta(seconds=590)
        assert schedule_due_scans(db_session, workspace_id=1, recover_inventory_transitions=False) == 0


@pytest.mark.parametrize("succeeded", [True, False])
def test_offer_verification_completion_preserves_scan_interval(db_session, succeeded):
    from backend.app import fast_dumping_offer_runtime as runtime
    from backend.app.fast_dumping_service import schedule_due_scans
    _product, _batch, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        job, _ = queue_scan(db_session, policy=policy, workspace_id=1, reason="test")
        db_session.commit()
    scan = _claim(db_session, 1)
    with workspace_context(1):
        complete_scan(db_session, workspace_id=1, job_id=job.id, agent_id="fast-agent",
                      lease_token=scan.lease_token, succeeded=True,
                      market_payload=_market(own="20000", competitor="19800"))
        db_session.commit()
    apply = _claim(db_session, 1)
    with workspace_context(1):
        runtime._complete_apply_v2(db_session, workspace_id=1, job_id=job.id,
            agent_id="fast-agent", lease_token=apply.lease_token,
            write_payload={"accepted":True,"verified":False,"status_code":200})
        db_session.commit()
        job.not_before_at = datetime.now(UTC) - timedelta(seconds=1)
        db_session.commit()
    verify = _claim(db_session, 1)
    with workspace_context(1):
        result = runtime._complete_verification_v2(db_session, workspace_id=1, job_id=job.id,
            agent_id="fast-agent", lease_token=verify.lease_token,
            observed_own_price_kzt=job.decision_json["target_price_kzt"] if succeeded else None,
            verification_succeeded=succeeded, error_code=None if succeeded else "offer_state_mismatch")
        db_session.commit()
        assert result["verified"] is succeeded
        assert state.active_job_id is None
        assert state.next_scan_at.replace(tzinfo=UTC) >= datetime.now(UTC) + timedelta(seconds=590)
        assert schedule_due_scans(db_session, workspace_id=1, recover_inventory_transitions=False) == 0


def test_attention_error_takes_priority_over_previous_floor_decision(db_session) -> None:
    _product, _batch, policy, state = _seed_fast_product(db_session)
    state.status = "own_offer_missing"
    state.decision_status = "floor_limited"
    db_session.commit()
    with workspace_context(1):
        payload = list_fast_dumping_products(db_session)
    assert payload["summary"]["attention"] == 1
    assert payload["summary"]["floor_limited"] == 0


@pytest.mark.parametrize("effective", [2, 0, 6])
def test_reprice_preserves_lower_positive_kaspi_stock(db_session, effective):
    from backend.app import fast_dumping_offer_runtime as runtime
    _product, _batch, policy, state = _seed_fast_product(db_session, quantity=5)
    with workspace_context(1):
        job, _ = queue_scan(db_session, policy=policy, workspace_id=1, reason="test")
        db_session.commit()
    scan = _claim(db_session, 1)
    with workspace_context(1):
        complete_scan(db_session, workspace_id=1, job_id=job.id, agent_id="fast-agent",
            lease_token=scan.lease_token, succeeded=True,
            market_payload=_market(own="20000", competitor="19800"))
        db_session.commit()
    apply = _claim(db_session, 1)
    with workspace_context(1):
        prepare_apply(db_session, workspace_id=1, job_id=job.id, agent_id="fast-agent",
            lease_token=apply.lease_token)
        args = dict(workspace_id=1, job_id=job.id, agent_id="fast-agent",
            lease_token=apply.lease_token, write_payload={"accepted": True,
                "verified": False, "effective_stock_count": effective,
                "error_code": "offer_state_pending"})
        if effective != 2:
            with pytest.raises(ValueError, match="Invalid effective inventory stock"):
                runtime._complete_apply_v2(db_session, **args)
            assert job.decision_json["stock_count"] == 5
            return
        runtime._complete_apply_v2(db_session, **args)
        assert state.inventory_on_hand == 5  # Physical FIFO is not rewritten.
        assert job.decision_json["crm_stock_count"] == 5
        assert job.decision_json["stock_count"] == 2
        job.status = "leased_verify"
        payload = runtime._serialize_claimed_job_v2(db_session, job=job, workspace_id=1)
        assert payload["target_stock_count"] == 2


@pytest.mark.parametrize("attempts,elapsed,delay", [(0, 0, 30), (1, 100, 60), (3, 300, 120), (7, 600, 180), (15, 1195, 5), (15, 1201, None)])
def test_pending_mutations_back_off_with_wall_clock_limit(db_session, attempts, elapsed, delay):
    from backend.app import fast_dumping_offer_runtime as runtime
    _product, _batch, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        job, _ = queue_scan(db_session, policy=policy, workspace_id=1, reason="test")
        job.status = "leased_verify"
        job.agent_id = "fast-agent"
        job.lease_token = "lease-token"
        job.lease_until = datetime.now(UTC) + timedelta(minutes=5)
        job.write_json = {"accepted": True, "offer_verify_attempts": attempts}
        state.last_applied_at = datetime.now(UTC) - timedelta(seconds=elapsed)
        db_session.commit()
        now = datetime.now(UTC)
        result = runtime._complete_verification_v2(db_session, workspace_id=1,
            job_id=job.id, agent_id="fast-agent", lease_token="lease-token",
            verification_succeeded=False, observed_own_price_kzt=None,
            error_code="kaspi_operation_in_progress", error_message='{"price": 20000}')
        if delay is None:
            assert not result.get("pending")
            assert state.active_job_id is None
        else:
            assert result["pending"]
            seconds = (job.not_before_at - now).total_seconds()
            assert delay - 1 <= seconds <= delay + 1
            assert job.status == "queued_verify"
            assert job.write_json["last_offer_verify"] == '{"price": 20000}'


@pytest.mark.parametrize("competitor", ["18000", "20010"])
def test_scan_reuses_rows_only_within_one_operation(db_session, competitor):
    from backend.app.fast_dumping_uow import fast_unit_of_work
    from backend.app import fast_dumping_service as svc
    product, _, policy, _ = _seed_fast_product(db_session)
    with workspace_context(1):
        job, _ = queue_scan(db_session, policy=policy, workspace_id=1, reason="test")
        db_session.commit()
    leased = _claim(db_session, 1)
    job_id, token = job.id, leased.lease_token
    db_session.expunge_all()
    reads = []
    def record(_conn, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith("SELECT"):
            reads.append(statement)
    event.listen(db_session.bind, "before_cursor_execute", record)
    try:
        with workspace_context(1), fast_unit_of_work(db_session, 1):
            result = svc.complete_scan(db_session, workspace_id=1, job_id=job_id,
                agent_id="fast-agent", lease_token=token, succeeded=True,
                market_payload=_market(own="20000", competitor=competitor))
            db_session.commit()
    finally:
        event.remove(db_session.bind, "before_cursor_execute", record)
    assert result["status"] in {"queued_apply", "watching", "floor_limited"}
    assert sum("FROM products " in sql for sql in reads) == 1
    assert sum("FROM fast_dumping_states " in sql for sql in reads) == 1
    assert sum("FROM fast_dumping_policies " in sql for sql in reads) == 1


def test_inventory_recovery_batches_latest_modes_and_ignores_failed_history(db_session):
    from backend.app.fast_dumping_service import _schedule_inventory_transitions
    from backend.app.fast_dumping_uow import fast_unit_of_work
    product, _, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        state.inventory_on_hand = 4
        for mode, status in [("preorder", "applied"), ("inventory", "applied"),
                             ("preorder", "failed")]:
            db_session.add(FastDumpingJob(workspace_id=1, product_id=product.id,
                policy_id=policy.id, status=status, decision_json={"fulfillment_mode": mode}))
        db_session.commit()
        reads = []
        def record(_conn, _cursor, statement, *_args):
            if statement.lstrip().upper().startswith("SELECT"):
                reads.append(statement)
        event.listen(db_session.bind, "before_cursor_execute", record)
        try:
            with fast_unit_of_work(db_session, 1):
                assert _schedule_inventory_transitions(db_session, 1, 20) == 0
        finally:
            event.remove(db_session.bind, "before_cursor_execute", record)
        assert len(reads) == 2
        assert state.active_job_id is None


@pytest.mark.parametrize("immediate", [True, False])
def test_fast_completion_never_reads_or_updates_legacy_xml(db_session, immediate):
    from backend.app.dumping_models import KaspiXmlFeed
    product, _, policy, _ = _seed_fast_product(db_session)
    with workspace_context(1):
        feed = KaspiXmlFeed(source_xml="legacy-source", generated_xml="legacy-generated", active=True)
        db_session.add(feed)
        job, _ = queue_scan(db_session, policy=policy, workspace_id=1, reason="test")
        db_session.commit()
    leased = _claim(db_session, 1)
    with workspace_context(1):
        complete_scan(db_session, workspace_id=1, job_id=job.id, agent_id="fast-agent",
            lease_token=leased.lease_token, succeeded=True,
            market_payload=_market(own="20000", competitor="18000"))
        db_session.commit()
    leased = _claim(db_session, 1)
    with workspace_context(1):
        prepared = prepare_apply(db_session, workspace_id=1, job_id=job.id,
            agent_id="fast-agent", lease_token=leased.lease_token)
        assert prepared["ready"]
        db_session.commit()
        def reject_xml(_conn, _cursor, statement, *_args):
            assert "kaspi_xml_feeds" not in statement.lower()
        event.listen(db_session.bind, "before_cursor_execute", reject_xml)
        try:
            complete_apply(db_session, workspace_id=1, job_id=job.id, agent_id="fast-agent",
                lease_token=leased.lease_token, write_payload={"accepted": True, "verified": immediate,
                    "error_code": None if immediate else "offer_state_pending",
                    "observed_own_price_kzt": prepared["target_price_kzt"]})
            db_session.commit()
            if not immediate:
                job.not_before_at = datetime.now(UTC) - timedelta(seconds=1)
                db_session.commit()
                leased = _claim(db_session, 1)
                complete_verification(db_session, workspace_id=1, job_id=job.id, agent_id="fast-agent",
                    lease_token=leased.lease_token, verification_succeeded=True,
                    observed_own_price_kzt=prepared["target_price_kzt"])
                db_session.commit()
        finally:
            event.remove(db_session.bind, "before_cursor_execute", reject_xml)
        assert job.status == "applied"
        assert feed.generated_xml == "legacy-generated"


@pytest.mark.parametrize(
    ("boundary", "cost"),
    [("1000", "700"), ("3000", "2350"), ("5000", "3800"), ("10000", "6550")],
)
@pytest.mark.parametrize("offset", [-1, 0])
def test_prepare_apply_enforces_profit_on_both_sides_of_tariff(
    db_session, boundary, cost, offset
):
    from backend.app.commerce.profit_calculator import calculate_line_economics

    _, batch, policy, state = _seed_fast_product(db_session)
    price = Decimal(boundary) + offset
    previous_price = price - 1
    cost = Decimal(cost)
    lower_band_profit = calculate_line_economics(
        unit_sale_price=Decimal(boundary) - 2,
        quantity=1,
        procurement_unit_cost=cost,
    ).net_profit
    with workspace_context(1):
        batch.unit_cost = cost
        policy.minimum_profit_kzt = lower_band_profit
        policy.undercut_step_kzt = 1
        job, _ = queue_scan(db_session, policy=policy, workspace_id=1, reason="test")
        db_session.commit()
    leased = _claim(db_session, 1)
    with workspace_context(1):
        result = complete_scan(
            db_session, workspace_id=1, job_id=job.id, agent_id="fast-agent",
            lease_token=leased.lease_token, succeeded=True,
            market_payload=_market(own=str(previous_price), competitor=str(price + 1)),
        )
        assert result["queued_apply"]
        assert Decimal(job.decision_json["target_price_kzt"]) == price
        db_session.commit()
    leased = _claim(db_session, 1)
    with workspace_context(1):
        assert state.safe_floor_kzt <= price
        result = prepare_apply(
            db_session, workspace_id=1, job_id=job.id, agent_id="fast-agent",
            lease_token=leased.lease_token,
        )
        assert result["ready"] == (offset == -1)
        if offset == 0:
            assert result["status"] == "minimum_profit_blocked"
            assert state.last_error_code == job.error_code == "minimum_profit_blocked"
            assert state.active_job_id is None
            assert state.next_scan_at is not None


def test_profit_guard_checks_rounded_payload_and_keeps_equality(db_session):
    from backend.app.fast_dumping_service import block_unprofitable_write

    _, _, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        job, _ = queue_scan(db_session, policy=policy, workspace_id=1, reason="test")
        assert block_unprofitable_write(
            state=state, job=job, policy=policy, target_price=Decimal("10656.99"),
            unit_cost=Decimal("6550.60"), now=datetime.now(UTC),
        ) is None
        assert block_unprofitable_write(
            state=state, job=job, policy=policy, target_price=Decimal("10655.99"),
            unit_cost=Decimal("6550.60"), now=datetime.now(UTC),
        )["status"] == "minimum_profit_blocked"
