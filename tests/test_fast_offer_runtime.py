from types import SimpleNamespace
from decimal import Decimal
import asyncio
import pytest

from backend.app.fast_dumping_offer_runtime import _clamp_preorder, _supplier_decision
from tools.kaspi_fast_offer_runtime import _matches, _parse_offer


@pytest.mark.parametrize("preorder,pending,write", [(8, False, True), (0, False, True), (None, False, False), (8, True, False), (0, True, False)])
def test_inventory_arrival_distinguishes_virtual_from_physical_stock(monkeypatch, preorder, pending, write):
    from tools import kaspi_fast_offer_runtime as runtime
    calls = []
    payloads = []
    live = SimpleNamespace(found=True, stock_count=5, preorder_days=preorder,
        pending=pending, price_kzt=20000, nested_available="yes", row_available=True,
        sku="sku", store_id="store", operation_type="IN_PROGRESS" if pending else None,
        processed=not pending, applied_before=None, query_mode="active", raw_status=None)
    async def post(url, token, payload, **kwargs):
        if url.endswith("prepare-apply"):
            return {"ready": True, "sku": "sku", "city_id": "city", "model": "model",
                    "stock_count": 16, "preorder_days": 0, "fulfillment_mode": "inventory", "target_price_kzt": "21000"}
        payloads.append(payload)
        return {"status": "done"}
    def write_offer(*args, **kwargs):
        calls.append(kwargs)
        live.stock_count = kwargs["stock_count"]
        live.preorder_days = 0
        live.price_kzt = kwargs["price"]
        return {"accepted": True, "status_code": 200}
    monkeypatch.setattr(runtime.base, "_post_json_with_retry", post)
    monkeypatch.setattr(runtime.base, "_log", lambda *a, **kw: None)
    monkeypatch.setattr(runtime.base, "_WRITE_LOCK", asyncio.Lock())
    monkeypatch.setattr(runtime, "read_offer_state", lambda *a, **kw: live)
    monkeypatch.setattr(runtime, "write_offer_state", write_offer)
    asyncio.run(runtime.process_apply(api_url="https://crm.example", token="test",
        job={"id": 1, "lease_token": "test"}, agent_id="agent", workspace_id=1,
        merchant_uid="merchant", store_id="store",
        merchant_session=SimpleNamespace(ensure_valid_sid=lambda: None)))
    assert bool(calls) is write
    if write:
        assert calls[0]["preorder_days"] == 0
        assert calls[0]["stock_count"] == (16 if preorder == 8 else 5)
        assert payloads[0]["verified"] is True
        assert payloads[0]["effective_stock_count"] == calls[0]["stock_count"]
    elif pending:
        assert payloads[0]["error_code"] == "waiting_existing_operation"
    else:
        assert payloads[0]["error_code"] == "kaspi_stock_lower_than_crm"


def test_merchant_bff_parser_uses_exact_sku_and_store():
    payload = {
        "data": [
            {
                "sku": "OTHER",
                "available": True,
                "availabilities": [{"storeId": "store", "stockCount": 99, "preOrder": 0, "available": "yes"}],
                "cityPrices": [{"cityId": "196220100", "value": 1}],
            },
            {
                "sku": "SKU-1",
                "available": True,
                "operationType": "IN_PROGRESS",
                "processed": False,
                "appliedBeforeDateTime": "2026-08-23T16:29:13",
                "availabilities": [
                    {"storeId": "wrong", "stockCount": 26, "preOrder": 10, "available": "yes"},
                    {"storeId": "store", "stockCount": 5, "preOrder": 6, "available": "yes"},
                ],
                "cityPrices": [{"cityId": "196220100", "value": 39999}],
            },
        ]
    }
    state = _parse_offer(
        payload=payload,
        sku="SKU-1",
        store_id="store",
        city_id="196220100",
        query_mode="active",
    )
    assert state is not None
    assert state.stock_count == 5
    assert state.preorder_days == 6
    assert state.price_kzt == 39999
    assert state.pending is True


def test_offer_match_supports_zero_state_and_preorder():
    zero = _parse_offer(
        payload={
            "data": [{
                "sku": "SKU",
                "available": False,
                "availabilities": [{"storeId": "S", "stockCount": 0, "preOrder": 0, "available": "no"}],
                "cityPrices": [{"cityId": "C", "value": 1000}],
            }]
        },
        sku="SKU",
        store_id="S",
        city_id="C",
        query_mode="inactive",
    )
    assert zero is not None
    assert _matches(zero, mode="off", stock=0, preorder=0, price=1000)

    preorder = _parse_offer(
        payload={
            "data": [{
                "sku": "SKU",
                "available": True,
                "availabilities": [{"storeId": "S", "stockCount": 5, "preOrder": 8, "available": "yes"}],
                "cityPrices": [{"cityId": "C", "value": 1000}],
            }]
        },
        sku="SKU",
        store_id="S",
        city_id="C",
        query_mode="active",
    )
    assert preorder is not None
    assert _matches(preorder, mode="preorder", stock=5, preorder=8, price=1000)


def test_supplier_decision_uses_monitor_delivery_and_virtual_stock():
    state = SimpleNamespace(
        competitor_price_kzt=Decimal("10000"),
        own_price_kzt=Decimal("10500"),
    )
    policy = SimpleNamespace(
        minimum_profit_kzt=Decimal("1000"),
        undercut_step_kzt=1,
        allow_price_raise=True,
    )
    source = SimpleNamespace(
        unit_cost_kzt=Decimal("5000"),
        delivery_days=8,
        name="Ozon",
    )
    decision = _supplier_decision(state=state, policy=policy, source=source)
    assert decision["fulfillment_mode"] == "preorder"
    assert decision["stock_count"] == 5
    assert decision["preorder_days"] == 8
    assert Decimal(decision["target_price_kzt"]) >= Decimal(decision["safe_floor_kzt"])


def test_preorder_is_bounded_for_supplier_monitoring():
    assert _clamp_preorder(-5) == 0
    assert _clamp_preorder(3) == 3
    assert _clamp_preorder(999) == 60


@pytest.mark.parametrize("reader", ["fast_dumping", "preorder"])
@pytest.mark.parametrize(
    ("responses", "refreshes", "succeeds"),
    [
        (("timeout", 200), [False], True),
        (("timeout", "timeout"), [False], False),
        ((503, 200), [False], True),
        ((403, 200), [False, True], True),
        ((403, 403), [False, True], False),
    ],
)
def test_offer_read_keeps_session_on_transport_error_and_refreshes_only_on_auth_error(
    monkeypatch, reader, responses, refreshes, succeeds,
):
    import httpx
    from tools import kaspi_fast_http_runtime, kaspi_fast_offer_runtime
    from tools.product_discovery.kaspi_offer_creator import MerchantOfferApi

    monkeypatch.setattr(kaspi_fast_http_runtime.time, "sleep", lambda _delay: None)
    replies = iter(responses)
    auth_calls = []
    requests = []

    def handle(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.url.path == "/bff/offer-view/list"
        assert request.url.params["t"] == "123456"
        reply = next(replies)
        if reply == "timeout":
            raise httpx.ConnectTimeout("timed out", request=request)
        return httpx.Response(reply, json={"data": [{
            "sku": "123456", "masterSku": "123456",
            "availabilities": [{"storeId": "store", "stockCount": 2, "preOrder": 0}],
            "cityPrices": [{"cityId": "city", "value": 5000}],
        }]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        def authenticated_client(*, force_refresh=False):
            auth_calls.append(force_refresh)
            return client

        session = SimpleNamespace(
            user_agent="test", merchant_uid="merchant",
            authenticated_client=authenticated_client,
        )

        def read():
            if reader == "preorder":
                return MerchantOfferApi(session, store_id="store", city_id="city").read_offer("123456")
            return kaspi_fast_offer_runtime.read_offer_state(
                session, merchant_uid="merchant", sku="123456", store_id="store", city_id="city",
            )

        if succeeds:
            assert read().price_kzt == 5000
        else:
            with pytest.raises((RuntimeError, httpx.HTTPError)):
                read()
        assert auth_calls == refreshes
        assert len(requests) == len(responses)


def test_pending_offer_with_target_values_waits_for_kaspi(monkeypatch):
    from tools import kaspi_fast_offer_runtime as runtime

    payloads = []
    live = runtime.OfferState(
        found=True, sku="sku", store_id="store", stock_count=5, preorder_days=0,
        nested_available="yes", row_available=True, price_kzt=21000, query_mode="active",
        operation_type="IN_PROGRESS", processed=False, applied_before=None, raw_status=None,
    )

    async def post(url, token, payload, **kwargs):
        if url.endswith("prepare-apply"):
            return {
                "ready": True, "sku": "sku", "city_id": "city", "stock_count": 5,
                "preorder_days": 0, "target_price_kzt": 21000, "fulfillment_mode": "inventory",
            }
        payloads.append(payload)
        return {"status": "done"}

    def unexpected_write(*args, **kwargs):
        pytest.fail("An offer with a pending Kaspi operation must not be written again")

    monkeypatch.setattr(runtime.base, "_post_json_with_retry", post)
    monkeypatch.setattr(runtime.base, "_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime.base, "_WRITE_LOCK", asyncio.Lock())
    monkeypatch.setattr(runtime, "read_offer_state", lambda *args, **kwargs: live)
    monkeypatch.setattr(runtime, "write_offer_state", unexpected_write)

    async def run():
        common = {
            "api_url": "https://crm.example", "token": "test", "agent_id": "agent",
            "workspace_id": 1, "merchant_uid": "merchant", "store_id": "store",
            "merchant_session": SimpleNamespace(),
        }
        await runtime.process_apply(job={"id": 1, "lease_token": "test"}, **common)
        verify_job = {
            "id": 1, "lease_token": "test", "merchant_sku": "sku", "city_id": "city",
            "target_stock_count": 5, "target_preorder_days": 0, "target_price_kzt": 21000,
        }
        await runtime.process_verify(job=verify_job, **common)
        live.operation_type = None
        live.processed = True
        await runtime.process_verify(job=verify_job, **common)

    asyncio.run(run())
    assert payloads[0]["verified"] is False
    assert payloads[0]["error_code"] == "waiting_existing_operation"
    assert payloads[1]["error_code"] == "kaspi_operation_in_progress"
    assert payloads[1]["observed_own_price_kzt"] is None
    assert payloads[2]["status"] == "succeeded"
    assert payloads[2]["observed_own_price_kzt"] == "21000"
