from datetime import UTC, datetime, timedelta
from decimal import Decimal
import pytest
from fastapi import HTTPException
from backend.app.full_automation_pricing import decide_automated_price
from backend.app.full_automation_api import (
    save_automation,
    AutomationSettings,
    read_automation,
)
from backend.app.fast_dumping_api import (
    upsert_fast_dumping_policy,
    FastDumpingPolicyUpsert,
)
from backend.app.fast_dumping_models import FastDumpingPolicy, FastDumpingJob
from backend.app import (
    fast_dumping_service as svc,
    fast_dumping_offer_runtime as runtime,
)
from backend.app.workspace_context import workspace_context
from tests.test_fast_dumping import _seed_fast_product
from backend.app.inventory_models import InventoryBatch


def offers():
    return [
        {"is_own": True, "price_kzt": "14000", "delivery_days": 1},
        {"price_kzt": "13999", "delivery_days": 5},
        {"price_kzt": "13999", "delivery_days": 6},
        {"price_kzt": "16000", "delivery_days": 1},
    ]


def decide(rows=None, **kwargs):
    return decide_automated_price(
        own_price_kzt=14000,
        safe_floor_kzt=13000,
        market_offers=rows or offers(),
        unit_cost_kzt=9000,
        offers_complete=True,
        **kwargs,
    )


def test_user_example_maximizes_profit_in_top_three():
    d = decide()
    assert d.target_price_kzt == Decimal("15999")
    assert d.write_allowed


def test_unknown_delivery_has_no_premium():
    rows = offers()
    rows[0]["delivery_days"] = None
    assert decide(rows).target_price_kzt == 13998


def test_faster_rivals_disallow_premium():
    rows = offers()
    rows[1]["delivery_days"] = 0
    assert decide(rows).target_price_kzt == 13998


def test_raise_2381_to_2549_when_only_cheapest_seller_is_slower():
    decision = decide_automated_price(own_price_kzt=2381, safe_floor_kzt=2000,
        unit_cost_kzt=1000, offers_complete=True,
        market_offers=[{"is_own": True, "price_kzt": 2381, "delivery_days": 2},
            {"price_kzt": 2380, "delivery_days": 5},
            {"price_kzt": 2550, "delivery_days": 2}])
    assert decision.target_price_kzt == 2549
    assert decision.write_allowed


def test_slower_cheapest_seller_does_not_pin_price_below_second_and_third():
    # LeoXpress field: the old per-seller minimum stopped at 4510 despite
    # enough delivery advantage to remain competitive in the first three.
    decision = decide_automated_price(
        own_price_kzt=3993, safe_floor_kzt=3158, unit_cost_kzt=1953,
        offers_complete=True,
        market_offers=[{"is_own": True, "price_kzt": 3993, "delivery_days": 1}]
            + [{"price_kzt": price, "delivery_days": days}
               for price, days in [(4100, 3), (4899, 4), (4900, 3), (4950, 2),
                                   (6600, 5), (6775, 2), (6780, 6)]],
    )
    assert decision.target_price_kzt == 4899
    assert decision.write_allowed
    assert 1 + sum(price <= decision.target_price_kzt
                   for price in (4100, 4899, 4900, 4950, 6600, 6775, 6780)) == 3


@pytest.mark.parametrize("own_price", [3999, 4998])
def test_user_3999_example_raises_once_and_stays_stable(own_price):
    decision = decide_automated_price(
        own_price_kzt=own_price, safe_floor_kzt=3000, unit_cost_kzt=1500,
        offers_complete=True,
        market_offers=[{"is_own": True, "price_kzt": own_price, "delivery_days": 1},
                       {"price_kzt": 4599, "delivery_days": 4},
                       {"price_kzt": 4999, "delivery_days": 1}],
    )
    assert decision.target_price_kzt == 4998
    assert decision.write_allowed == (own_price != 4998)


def test_profit_raise_stops_before_fourth_place_in_large_field():
    decision = decide_automated_price(own_price_kzt=2381, safe_floor_kzt=2000,
        unit_cost_kzt=1000, offers_complete=True,
        market_offers=[{"is_own": True, "price_kzt": 2381, "delivery_days": 2}]
            + [{"price_kzt": p, "delivery_days": 2} for p in (2380, 2550, 2800, 3500)])
    assert decision.target_price_kzt == 2379
    assert 1 + sum(p <= decision.target_price_kzt for p in (2380,2550,2800,3500)) == 1


@pytest.mark.parametrize("rival_days", [0, 2, None])
def test_equal_faster_or_unknown_delivery_never_justifies_higher_price(rival_days):
    decision = decide_automated_price(own_price_kzt=2589, safe_floor_kzt=2000,
        unit_cost_kzt=1000, offers_complete=True,
        market_offers=[{"is_own": True, "price_kzt": 2589, "delivery_days": 2},
            {"price_kzt": 2380, "delivery_days": 5},
            {"price_kzt": 2550, "delivery_days": rival_days},
            {"price_kzt": 2590, "delivery_days": 2}])
    assert decision.target_price_kzt == 2549
    assert decision.write_allowed


@pytest.mark.parametrize("gap, expected", [(0, 2549), (1, 2677), (2, 2805), (3, 2932), (10, 2932)])
def test_delivery_premium_scales_with_price_and_has_total_cap(gap, expected):
    decision = decide_automated_price(own_price_kzt=2382, safe_floor_kzt=2000,
        unit_cost_kzt=1000, offers_complete=True,
        config={"delivery_advantage_days": 4},  # Existing defaults need no resave.
        market_offers=[{"is_own": True, "price_kzt": 2382, "delivery_days": 2},
            {"price_kzt": 2550, "delivery_days": 2 + gap}])
    assert decision.target_price_kzt == expected


def test_delivery_premium_never_breaks_top_three_price_boundary():
    decision = decide_automated_price(own_price_kzt=2382, safe_floor_kzt=2000,
        unit_cost_kzt=1000, offers_complete=True,
        market_offers=[{"is_own": True, "price_kzt": 2382, "delivery_days": 2}]
            + [{"price_kzt": p, "delivery_days": 12} for p in (2380, 2550, 2590, 3500)])
    assert decision.target_price_kzt == 2589


def test_zero_premium_preserves_one_tenge_undercut():
    assert decide(config={"delivery_premium_percent_per_day": 0}).target_price_kzt == 13998


def test_floor_never_undercut_when_top_three_impossible():
    d = decide_automated_price(
        own_price_kzt=14000,
        safe_floor_kzt=15000,
        market_offers=offers(),
        unit_cost_kzt=10000,
        offers_complete=True,
        target_position=1,
    )
    assert d.target_price_kzt == 15000 and d.status == "floor_limited"


@pytest.mark.parametrize("own_price", [6776, 4499, 3800])
def test_external_price_below_floor_moves_to_floor_once(own_price):
    decision = decide_automated_price(
        own_price_kzt=own_price,
        safe_floor_kzt=4499,
        unit_cost_kzt=3093,
        offers_complete=True,
        market_offers=[
            {"is_own": True, "price_kzt": own_price, "delivery_days": 2},
            {"price_kzt": 3999, "delivery_days": 2},
        ],
    )

    assert decision.status == "floor_limited"
    assert decision.target_price_kzt == 4499
    assert decision.write_allowed is (own_price != 4499)


def test_owned_offer_alone_cannot_trigger_floor_reduction():
    decision = decide_automated_price(
        own_price_kzt=6776,
        safe_floor_kzt=4499,
        unit_cost_kzt=3093,
        offers_complete=True,
        market_offers=[
            {"is_own": True, "price_kzt": 6776, "delivery_days": 2},
            {"is_owned_peer": True, "price_kzt": 3999, "delivery_days": 2},
            {"price_kzt": 7000, "delivery_days": 2},
        ],
        target_position=1,
    )

    assert decision.target_price_kzt == 6776
    assert not decision.write_allowed


def test_missing_coverage_blocks_writes():
    d = decide_automated_price(
        own_price_kzt=14000,
        safe_floor_kzt=13000,
        market_offers=offers(),
        unit_cost_kzt=9000,
    )
    assert not d.write_allowed and d.status == "automation_market_incomplete"


def test_price_cap_and_sales_experiment():
    assert decide(config={"maximum_price_kzt": 15000}).target_price_kzt == 15000
    assert decide(target_position=2).target_price_kzt == 13998


def test_logistics_jump_maximizes_net_profit():
    d = decide_automated_price(
        own_price_kzt=4900,
        safe_floor_kzt=4000,
        market_offers=[
            {"is_own": True, "price_kzt": 4900, "delivery_days": 1},
            {"price_kzt": 5100, "delivery_days": 1},
        ],
        unit_cost_kzt=3000,
        offers_complete=True,
    )
    assert d.target_price_kzt == 4999


def test_mode_restores_rules_and_blocks_old_editor(db_session):
    product, batch, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        save_automation(
            product.id, AutomationSettings(minimum_profit_kzt=2000), db_session
        )
        assert policy.pricing_mode == "automation" and policy.minimum_profit_kzt == 2000
        assert svc._policy_interval_seconds(policy) == 120
        with pytest.raises(HTTPException) as exc:
            upsert_fast_dumping_policy(
                product.id, FastDumpingPolicyUpsert(), db_session
            )
        assert exc.value.status_code == 409
        listing = read_automation(db_session)
        assert listing["items"][0]["automation"]["enabled"]
        save_automation(product.id, AutomationSettings(enabled=False), db_session)
        assert policy.pricing_mode == "manual" and policy.minimum_profit_kzt == 1000
        assert policy.undercut_step_kzt == 10 and policy.scan_interval_seconds == 600


def test_auto_scan_precedes_old_manual_backlog_and_retains_fairness(db_session):
    p, batch, manual, state = _seed_fast_product(db_session)
    with workspace_context(1):
        from backend.app.models import Product

        auto_product = Product(
            kaspi_product_id="other",
            merchant_sku="other",
            name="Other",
            sale_enabled=True,
        )
        db_session.add(auto_product)
        db_session.flush()
        db_session.add(InventoryBatch(product_id=auto_product.id, received_at=datetime.now(UTC),
                                      quantity_received=1, quantity_remaining=1, unit_cost=1000))
        auto = FastDumpingPolicy(
            product_id=auto_product.id, pricing_mode="automation", enabled=True
        )
        db_session.add(auto)
        db_session.flush()
        svc.ensure_state(db_session, policy=auto, workspace_id=1)
        old, _ = svc.queue_scan(
            db_session, policy=manual, workspace_id=1, reason="test"
        )
        new, _ = svc.queue_scan(db_session, policy=auto, workspace_id=1, reason="test")
        svc._AUTO_SCAN_STREAK[1] = 0
        assert svc.claim_job(db_session, workspace_id=1, agent_id="test").id == new.id
        # Next available ordinary job still proceeds when auto is already leased.
        assert svc.claim_job(db_session, workspace_id=1, agent_id="test").id == old.id


def test_missing_sales_preserves_profit_first_top_three_and_resets_old_target(db_session):
    from backend.app.full_automation_service import observe_sales

    p, batch, policy, state = _seed_fast_product(db_session)
    policy.pricing_mode = "automation"
    policy.automation_config = {"observation_hours": 1}
    state.own_price_kzt = 14000
    state.automation_json = {
        "observed_price": "14000",
        "exposure_started_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat(),
        "target_position": 1,
    }
    with workspace_context(1):
        assert (
            observe_sales(db_session, policy=policy, state=state)["target_position"]
            == 3
        )
        assert (
            observe_sales(db_session, policy=policy, state=state)["target_position"]
            == 3
        )


def test_complete_scan_auto_uses_fresh_full_market(db_session):
    p, batch, policy, state = _seed_fast_product(db_session)
    policy.pricing_mode = "automation"
    policy.minimum_profit_kzt = 0
    with workspace_context(1):
        job, _ = svc.queue_scan(
            db_session, policy=policy, workspace_id=1, reason="test"
        )
        job = svc.claim_job(db_session, workspace_id=1, agent_id="test")
        result = runtime._complete_scan_v2(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="test",
            lease_token=job.lease_token,
            succeeded=True,
            market_payload={
                "own_price_kzt": "14000",
                "competitor_price_kzt": "13999",
                "market_context_ok": True,
                "page_visible_price_kzt": "13999",
                "offers": offers(),
                "offers_complete": True,
                "seller_count": 4,
            },
        )
        assert result["queued_apply"]
        assert state.target_price_kzt == 15999
        assert state.automation_json["offers_complete"]


def test_slower_seller_raise_survives_scan_and_inventory_apply_recheck(db_session):
    _, batch, policy, state = _seed_fast_product(db_session)
    policy.pricing_mode = "automation"
    policy.minimum_profit_kzt = 500
    batch.unit_cost = 1953
    with workspace_context(1):
        db_session.flush()
        job, _ = svc.queue_scan(db_session, policy=policy, workspace_id=1, reason="test")
        job = svc.claim_job(db_session, workspace_id=1, agent_id="test")
        result = runtime._complete_scan_v2(
            db_session, workspace_id=1, job_id=job.id, agent_id="test",
            lease_token=job.lease_token, succeeded=True,
            market_payload={
                "own_price_kzt": "3993", "competitor_price_kzt": "4100",
                "market_context_ok": True, "page_visible_price_kzt": "3993",
                "offers_complete": True, "seller_count": 4,
                "offers": [{"is_own": True, "price_kzt": "3993", "delivery_days": 1},
                           {"price_kzt": "4100", "delivery_days": 3},
                           {"price_kzt": "4899", "delivery_days": 4},
                           {"price_kzt": "4900", "delivery_days": 3}],
            },
        )
        assert result["queued_apply"]
        assert state.target_price_kzt == 4899
        job = svc.claim_job(db_session, workspace_id=1, agent_id="test")
        prepared = runtime._prepare_apply_v2(
            db_session, workspace_id=1, job_id=job.id, agent_id="test", lease_token=job.lease_token)
        assert prepared["ready"]
        assert Decimal(prepared["target_price_kzt"]) == 4899


@pytest.mark.parametrize("fulfillment_mode", ["inventory", "preorder"])
def test_external_price_below_floor_queues_safe_price_through_apply(db_session, fulfillment_mode):
    with workspace_context(1):
        if fulfillment_mode == "inventory":
            _, cost_source, policy, state = _seed_fast_product(db_session)
            cost_source.unit_cost = Decimal("3093")
        else:
            from tests.test_fast_supplier_events import _seed_fast_supplier

            _, cost_source, policy = _seed_fast_supplier(db_session)
            cost_source.current_price = Decimal("3093")
            state = svc.ensure_state(db_session, policy=policy, workspace_id=1)
        policy.pricing_mode = "automation"
        policy.minimum_profit_kzt = Decimal("500")
        db_session.flush()
        svc.queue_scan(db_session, policy=policy, workspace_id=1, reason="external_below_floor")
        job = svc.claim_job(db_session, workspace_id=1, agent_id="test")
        result = runtime._complete_scan_v2(
            db_session, workspace_id=1, job_id=job.id, agent_id="test",
            lease_token=job.lease_token, succeeded=True,
            market_payload={
                "own_price_kzt": "6776", "competitor_price_kzt": "3999",
                "market_context_ok": True, "page_visible_price_kzt": "3999",
                "offers_complete": True, "seller_count": 2,
                "offers": [
                    {"is_own": True, "price_kzt": "6776", "delivery_days": 2},
                    {"price_kzt": "3999", "delivery_days": 2},
                ],
            },
        )

        assert result["queued_apply"]
        assert result["decision"]["status"] == "floor_limited"
        assert state.safe_floor_kzt == state.target_price_kzt == Decimal("4499")
        job = svc.claim_job(db_session, workspace_id=1, agent_id="test")
        prepared = runtime._prepare_apply_v2(
            db_session, workspace_id=1, job_id=job.id, agent_id="test", lease_token=job.lease_token,
        )
        assert prepared["ready"]
        assert prepared["fulfillment_mode"] == fulfillment_mode
        assert Decimal(prepared["target_price_kzt"]) == 4499


def test_pending_verification_blocks_mode_transition(db_session):
    product, batch, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        job, _ = svc.queue_scan(
            db_session, policy=policy, workspace_id=1, reason="test"
        )
        job.status = "queued_verify"
        with pytest.raises(HTTPException) as exc:
            save_automation(product.id, AutomationSettings(), db_session)
        assert exc.value.status_code == 409
        assert job.status == "queued_verify" and policy.pricing_mode == "manual"


def test_other_workspace_cannot_enable_product(db_session):
    product, batch, policy, state = _seed_fast_product(db_session, workspace_id=3)
    with workspace_context(3):
        product.workspace_id = 3
        db_session.commit()
    with workspace_context(1):
        with pytest.raises(HTTPException) as exc:
            save_automation(product.id, AutomationSettings(), db_session)
        assert exc.value.status_code == 404
        assert policy.pricing_mode == "manual"


def test_four_priority_scan_slots_leave_fifth_for_ordinary_backlog(db_session):
    product, batch, manual, state = _seed_fast_product(db_session)
    with workspace_context(1):
        from backend.app.models import Product

        product2 = Product(
            kaspi_product_id="auto-fairness",
            merchant_sku="auto-fairness",
            name="Auto",
            sale_enabled=True,
        )
        db_session.add(product2)
        db_session.flush()
        auto = FastDumpingPolicy(product_id=product2.id, pricing_mode="automation")
        db_session.add(auto)
        db_session.flush()
        svc.ensure_state(db_session, policy=auto, workspace_id=1)
        old, _ = svc.queue_scan(
            db_session, policy=manual, workspace_id=1, reason="test"
        )
        new, _ = svc.queue_scan(db_session, policy=auto, workspace_id=1, reason="test")
        svc._AUTO_SCAN_STREAK[1] = 4
        assert svc.claim_job(db_session, workspace_id=1, agent_id="test").id == old.id


def test_supplier_auto_mode_uses_delivery_profit_strategy_and_rechecks_floor(
    db_session,
):
    from tests.test_fast_supplier_events import _seed_fast_supplier
    from backend.app.fast_dumping_supplier_pricing import _supplier_decision
    from backend.app.dumping_service import resolve_cost_source

    product, supplier_product, policy = _seed_fast_supplier(db_session)
    policy.pricing_mode = "automation"
    with workspace_context(1):
        state = svc.ensure_state(db_session, policy=policy, workspace_id=1)
        state.own_price_kzt = 14000
        state.offers_json = offers()
        state.automation_json = {"offers_complete": True}
        source = resolve_cost_source(
            db_session, product_id=product.id, inventory_first=True
        )
        d = _supplier_decision(state=state, policy=policy, source=source)
        assert Decimal(d["target_price_kzt"]) == 15999
        assert d["fulfillment_mode"] == "preorder" and d["preorder_days"] == 6
        supplier_product.current_price = Decimal("20000")
        db_session.flush()
        source = resolve_cost_source(
            db_session, product_id=product.id, inventory_first=True
        )
        d = _supplier_decision(state=state, policy=policy, source=source)
        assert Decimal(d["target_price_kzt"]) >= Decimal(d["safe_floor_kzt"])


def test_only_real_non_cancelled_kaspi_orders_restore_profit_priority(db_session):
    from backend.app.full_automation_service import observe_sales
    from backend.app.models import (
        MarketplaceAccount,
        MarketplaceOrder,
        MarketplaceOrderLine,
    )

    product, batch, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        account = MarketplaceAccount(
            workspace_id=1,
            provider="kaspi",
            external_account_id="sales-test",
            display_name="Sales",
        )
        db_session.add(account)
        db_session.flush()
        for status, quantity in [("cancelled", 50), ("returned", 50), ("delivered", 2)]:
            order = MarketplaceOrder(
                marketplace_account_id=account.id,
                external_order_id=status,
                status=status,
                total_amount=14000 * quantity,
                ordered_at=datetime.now(UTC) - timedelta(minutes=10),
            )
            db_session.add(order)
            db_session.flush()
            db_session.add(
                MarketplaceOrderLine(
                    marketplace_order_id=order.id,
                    external_line_id="1",
                    product_id=None,
                    merchant_sku=product.merchant_sku,
                    title=product.name,
                    quantity=quantity,
                    unit_price=14000,
                    line_total=14000 * quantity,
                )
            )
        db_session.flush()
        policy.pricing_mode = "automation"
        state.own_price_kzt = 14000
        state.automation_json = {
            "observed_price": "14000",
            "exposure_started_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
            "target_position": 1,
        }
        observed = observe_sales(db_session, policy=policy, state=state)
        assert observed["orders_units"] == 2 and observed["target_position"] == 3


def test_automation_supports_more_than_eight_cards(db_session):
    from backend.app.models import Product

    product, batch, policy, state = _seed_fast_product(db_session)
    with workspace_context(1):
        for i in range(8):
            p = Product(
                kaspi_product_id=f"cap-{i}", merchant_sku=f"cap-{i}", name="Capacity"
            )
            db_session.add(p)
            db_session.flush()
            db_session.add(
                FastDumpingPolicy(
                    product_id=p.id, pricing_mode="automation", enabled=True
                )
            )
        db_session.flush()
        save_automation(product.id, AutomationSettings(), db_session)
        assert policy.pricing_mode == "automation"
        assert read_automation(db_session)["capacity"] is None


def test_owned_shop_cannot_become_an_undercut_target():
    rows = offers()
    rows[1].update(is_owned_group=True, delivery_days=1, price_kzt="13500")
    rows[2].update(is_owned_group=True, delivery_days=1, price_kzt="13600")
    rows.append({"price_kzt": "13700", "delivery_days": 1, "is_owned_group": True})
    d = decide(rows)
    assert d.target_price_kzt >= 14000 and d.status == "owned_peer_guard"


def test_auto_stable_price_does_not_create_merchant_retry_loop(db_session):
    product, batch, policy, state = _seed_fast_product(db_session)
    policy.pricing_mode = "automation"
    policy.minimum_profit_kzt = 0
    with workspace_context(1):
        job, _ = svc.queue_scan(
            db_session, policy=policy, workspace_id=1, reason="stable"
        )
        job = svc.claim_job(db_session, workspace_id=1, agent_id="test")
        rows = offers()
        rows[0]["price_kzt"] = "15999"
        result = runtime._complete_scan_v2(
            db_session,
            workspace_id=1,
            job_id=job.id,
            agent_id="test",
            lease_token=job.lease_token,
            succeeded=True,
            market_payload={
                "own_price_kzt": "15999",
                "competitor_price_kzt": "13999",
                "market_context_ok": True,
                "offers": rows,
                "offers_complete": True,
            },
        )
        assert not result["queued_apply"]
        assert state.status == "watching" and state.active_job_id is None
        assert state.next_scan_at > datetime.now(UTC) + timedelta(seconds=60)
        assert job.status == "watching"


def test_no_competitor_still_protects_floor_and_never_raises_without_limit():
    d = decide_automated_price(
        own_price_kzt=14000,
        safe_floor_kzt=15000,
        unit_cost_kzt=10000,
        market_offers=[{"is_own": True, "price_kzt": "14000"}],
        offers_complete=True,
    )
    assert d.target_price_kzt == 15000 and d.write_allowed
    d = decide_automated_price(
        own_price_kzt=14000,
        safe_floor_kzt=13000,
        unit_cost_kzt=9000,
        market_offers=[{"is_own": True, "price_kzt": "14000"}],
        offers_complete=True,
    )
    assert d.target_price_kzt == 14000 and not d.write_allowed


def test_conflicting_maximum_price_and_floor_block_write():
    d = decide(config={"maximum_price_kzt": 12000})
    assert not d.write_allowed and d.status == "floor_limited"


def test_inline_settings_save_context_and_restore_manual_rules_atomically(db_session):
    product, _, policy, _ = _seed_fast_product(db_session)
    manual = FastDumpingPolicyUpsert(
        undercut_step_kzt=17, minimum_profit_kzt=1300,
        scan_interval_seconds=900, city_id="750000000", zone_id="ZONE2",
    )
    with workspace_context(1):
        save_automation(product.id, AutomationSettings(
            minimum_profit_kzt=2500, manual_policy=manual,
        ), db_session)
        assert policy.pricing_mode == "automation"
        assert policy.minimum_profit_kzt == 2500
        assert policy.city_id == "750000000" and policy.zone_id == "ZONE2"
        assert policy.automation_config["previous"]["undercut_step_kzt"] == 17
        assert "manual_policy" not in policy.automation_config
        save_automation(product.id, AutomationSettings(enabled=False), db_session)
        assert policy.minimum_profit_kzt == 1300
        assert policy.undercut_step_kzt == 17 and policy.scan_interval_seconds == 900
        save_automation(product.id, AutomationSettings(), db_session)
        save_automation(product.id, AutomationSettings(
            enabled=False, manual_policy=FastDumpingPolicyUpsert(
                minimum_profit_kzt=1700, undercut_step_kzt=23, enabled=False,
            ),
        ), db_session)
        assert policy.pricing_mode == "manual" and not policy.enabled
        assert policy.minimum_profit_kzt == 1700 and policy.undercut_step_kzt == 23


def test_removed_pages_redirect_to_fast_settings():
    from backend.app.ui import crm_dumping, full_automation_page
    for view in (crm_dumping, full_automation_page):
        response = view()
        assert response.status_code == 307
        assert response.headers["location"] == "/crm/fast-dumping"


def test_automation_excludes_offers_below_verified_buyer_context():
    from backend.app.full_automation_pricing import decide_automated_price

    decision = decide_automated_price(
        own_price_kzt=9000,
        safe_floor_kzt=7000,
        unit_cost_kzt=4000,
        offers_complete=True,
        page_visible_price_kzt=9000,
        market_offers=[
            {"is_own": True, "price_kzt": 9000, "delivery_days": 1},
            {"price_kzt": 9400, "delivery_days": 1},
            {"price_kzt": 8100, "delivery_days": 1, "used_for_dumping": False},
        ],
    )
    assert decision.target_price_kzt == 9399
