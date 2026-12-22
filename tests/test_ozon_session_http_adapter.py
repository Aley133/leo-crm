from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from backend.app.ozon_monitor_offer import OZON_EXACT_CARD_VERSION
from backend.app.supplier_adapters.base import AccessStrategy, AdapterRequest
from backend.app.supplier_adapters.errors import AdapterBlockedError, AdapterNotFoundError, AdapterParseError
from tools.ozon_http import adapter as adapter_module
from tools.ozon_http.adapter import OzonSessionHttpAdapter
from tools.ozon_http.session_client import OzonSessionHttpClient


URL = "https://www.ozon.kz/product/pinned-123456789/"


class FakeResolver:
    def resolve(self):
        return object()

    def invalidate(self):
        return None


@pytest.fixture
def client(monkeypatch):
    client = object.__new__(OzonSessionHttpClient)
    client.config = SimpleNamespace(expected_currency="KZT")
    client.profile = SimpleNamespace(
        origin="https://www.ozon.kz",
        rewritten_page_url=lambda url: url,
        request_headers_for_page=lambda url: {},
    )
    client.close = lambda: None
    monkeypatch.setattr(adapter_module, "OzonSessionHttpClient", lambda _profile: client)
    return client


def _read():
    return asyncio.run(OzonSessionHttpAdapter(FakeResolver()).fetch(AdapterRequest(17, URL, "999999999")))


def _attempt(price: str | None = "12 865 ₸", *, final_url: str = URL) -> dict:
    return {
        "status_code": 200,
        "blocked": False,
        "final_url": final_url,
        "payload": {"widgetStates": {
            "webPrice-123456789-default-1": {
                "finalPrice": price,
                "oldPrice": "37 963 ₸",
                "installmentPrice": "3 217 ₸",
                "cheaperOffer": {"finalPrice": "5 886 ₸"},
                "seller": {"id": "42", "name": "Поставщик"},
            },
            "webOtherOffersFromSellers-123456789-default-1": {
                "title": "Есть дешевле от 5 886 ₸",
                "price": "5 886 ₸",
            },
            "webRecommendation-123456789-default-1": {"price": "500 ₸"},
            "webPrice-987654321-default-1": {"finalPrice": "5 886 ₸"},
        }},
    }


def test_monitor_reads_the_pinned_price_without_opening_other_sellers(client):
    def storefront(url, *, headers):
        assert url == URL
        return _attempt()
    client._do = storefront
    offer = _read()
    assert offer.price == 12865
    assert offer.currency == "KZT"
    assert offer.seller == "Поставщик"
    assert offer.adapter_schema_version == OZON_EXACT_CARD_VERSION
    assert OzonSessionHttpAdapter.access_strategy == AccessStrategy.DIRECT_HTTP
    assert offer.raw_metadata["offer_product_url"] == URL
    assert offer.raw_metadata["offer_sku"] == "123456789"
    assert offer.raw_metadata["seller_id"] == "42"
    assert offer.raw_metadata["source"] == "product_page.webPrice-123456789-default-1.finalPrice"


def test_monitor_rejects_redirect_to_a_cheaper_product(client):
    redirect = "https://www.ozon.kz/page/json/v2?" + urlencode({"url": "/product/other-987654321/"})
    client._do = lambda *args, **kwargs: _attempt(final_url=redirect)
    with pytest.raises(AdapterParseError):
        _read()


def test_monitor_accepts_the_composer_response_for_the_pinned_card(client):
    response = "https://www.ozon.kz/page/json/v2?" + urlencode({"url": "/product/pinned-123456789/"})
    client._do = lambda *args, **kwargs: _attempt("9 999 ₸", final_url=response)
    assert _read().price == 9999


def test_monitor_uses_main_price_when_ozon_has_an_internal_widget_id(client):
    attempt = _attempt()
    widget = {"price": "12 865 ₸", "oldPrice": "37 963 ₸"}
    attempt["payload"]["widgetStates"] = {"webPrice-999999999-default-1": widget}
    client._do = lambda *args, **kwargs: attempt
    assert _read().price == 12865


def test_monitor_rejects_a_redirect_that_drops_the_pinned_seller(client):
    client._do = lambda *args, **kwargs: _attempt()
    request = AdapterRequest(17, URL + "?seller=42", "123456789")
    with pytest.raises(AdapterParseError):
        asyncio.run(OzonSessionHttpAdapter(FakeResolver()).fetch(request))


def test_monitor_cannot_use_missing_price_as_stock_or_fall_back_to_a_different_card(client):
    client._do = lambda *args, **kwargs: _attempt(price=None)
    with pytest.raises(AdapterParseError):
        _read()


def test_session_adapter_classifies_blocked_response(client):
    client._do = lambda *args, **kwargs: {"status_code": 403, "blocked": True}
    with pytest.raises(AdapterBlockedError):
        _read()


def test_monitor_recognizes_explicit_out_of_stock_from_card_json(client):
    attempt = _attempt(price=None)
    attempt["payload"]["widgetStates"]["webOutOfStock"] = json.dumps({"title": "Товар закончился"})
    client._do = lambda *args, **kwargs: attempt
    offer = _read()
    assert offer.available is False
    assert offer.stock == 0
    assert offer.price is None
    assert offer.raw_metadata["source"] == "product_page.webOutOfStock"


def test_monitor_ignores_stock_message_for_another_sku(client):
    attempt = _attempt(price=None)
    attempt["payload"]["widgetStates"]["webOutOfStock-987654321-default-1"] = {
        "skuId": "987654321",
        "title": "Товар закончился",
    }
    client._do = lambda *args, **kwargs: attempt
    with pytest.raises(AdapterParseError, match="no confirmed KZT price"):
        _read()


@pytest.mark.parametrize(
    ("widget", "message", "error"),
    [
        ("error", "Такой страницы не существует", AdapterNotFoundError),
        ("webOutOfStock", "Товар закончился", None),
        ("webRecommendation", "Товар закончился", AdapterParseError),
    ],
)
def test_monitor_checks_storefront_widgets_when_the_composer_has_no_price(client, widget, message, error):
    composer_url = "https://www.ozon.kz/page/json/v2?" + urlencode({"url": "/product/pinned-123456789/"})

    def storefront(url, *, headers, inspect_product_html=False):
        if not inspect_product_html:
            assert url == composer_url
            return _attempt(price=None, final_url=composer_url)
        assert url == URL
        return OzonSessionHttpClient._do(client, url, headers={"accept": "text/html"}, inspect_product_html=True)

    client.session = SimpleNamespace(get=lambda *args, **kwargs: SimpleNamespace(
        status_code=200,
        text=(
            f'<div data-widget="{widget}"><h2>{message}</h2></div>'
            '<div data-widget="webRecommendation">Есть дешевле 500 ₸</div>'
        ),
        url=URL,
        content=b"",
        headers={"content-type": "text/html"},
    ))
    client.config.timeout = 5
    client.profile.merge_cookie_values = lambda updates: 0
    client.profile.rewritten_page_url = lambda url: composer_url
    client._do = storefront

    if error:
        with pytest.raises(error):
            _read()
    else:
        offer = _read()
        assert offer.price is None
        assert offer.available is False


def test_monitor_ignores_unavailable_html_after_a_redirect(client):
    def storefront(url, *, headers, inspect_product_html=False):
        if not inspect_product_html:
            return _attempt(price=None)
        return {
            "status_code": 200,
            "final_url": "https://www.ozon.kz/product/other-987654321/",
            "unavailability": "out_of_stock",
        }

    client._do = storefront
    with pytest.raises(AdapterParseError, match="no confirmed KZT price"):
        _read()


@pytest.mark.parametrize(
    ("product_id", "has_stock_widget", "available"),
    [
        ("123456789", True, False),
        ("987654321", True, None),
        ("123456789", False, None),
    ],
)
def test_monitor_requires_the_same_id_and_the_sold_out_widget_on_search_redirect(
    client, product_id, has_stock_widget, available,
):
    page_url = "https://www.ozon.kz/search/?text=vitamin&product_id=" + product_id
    composer_url = "https://www.ozon.kz/page/json/v2?" + urlencode({
        "url": "/search/?text=vitamin&product_id=" + product_id,
    })
    stock_widget = ' data-widget="webOutOfStock"' if has_stock_widget else ""
    html = (
        '<div data-widget="webPdpGrid"><div data-widget="textBlock">Товар закончился</div>'
        f'<div data-widget="webPdpGrid"><div{stock_widget}>5 348 ₸ Инозитол</div></div></div>'
        '<div data-widget="webRecommendation">Есть дешевле 500 ₸</div>'
    )

    def storefront(url, *, headers, inspect_product_html=False):
        if inspect_product_html:
            assert url == URL
            return OzonSessionHttpClient._do(client, url, headers={"accept": "text/html"}, inspect_product_html=True)
        return _attempt("500 ₸", final_url=composer_url)

    client.session = SimpleNamespace(get=lambda *args, **kwargs: SimpleNamespace(
        status_code=200,
        text=html,
        url=page_url,
        content=b"",
        headers={"content-type": "text/html"},
    ))
    client.config.timeout = 5
    client.profile.merge_cookie_values = lambda updates: 0
    client._do = storefront

    if available is None:
        with pytest.raises(AdapterParseError, match="redirected away"):
            _read()
    else:
        offer = _read()
        assert offer.available is available
        assert offer.price is None
