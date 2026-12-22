from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Callable
from urllib.parse import urlparse

from backend.app.ozon_monitor_offer import OZON_EXACT_CARD_VERSION, ozon_product_id
from backend.app.supplier_adapters.base import AccessStrategy, AdapterRequest, NormalizedOffer
from backend.app.supplier_adapters.errors import (
    AdapterAuthRequiredError,
    AdapterBlockedError,
    AdapterNetworkError,
    AdapterNotFoundError,
    AdapterParseError,
    AdapterRateLimitedError,
    AdapterTimeoutError,
)

from .resolver import OzonSessionResolver, OzonSessionUnavailableError
from .session_client import OzonSessionHttpClient


class OzonSessionHttpAdapter:
    """Fast Ozon adapter backed by the lab's accepted HTTP session."""

    code = OZON_EXACT_CARD_VERSION
    access_strategy = AccessStrategy.DIRECT_HTTP

    def __init__(self, resolver: OzonSessionResolver | None = None) -> None:
        self.resolver = resolver or OzonSessionResolver()
        # The storefront session is fast, but bursts from three CRM workers
        # were producing gateway/network noise. Two in-flight reads still scan
        # the whole catalog quickly without hammering one imported session.
        self._request_gate = asyncio.Semaphore(2)

    async def fetch(self, request: AdapterRequest) -> NormalizedOffer:
        self._validate_url(request.url)
        try:
            async with self._request_gate:
                result = await asyncio.to_thread(self._fetch_sync, request.url)
        except OzonSessionUnavailableError as exc:
            raise AdapterAuthRequiredError(str(exc)) from exc
        except TimeoutError as exc:
            raise AdapterTimeoutError(str(exc)) from exc
        except AdapterParseError:
            raise
        except Exception as exc:
            name = type(exc).__name__.casefold()
            if "timeout" in name:
                raise AdapterTimeoutError(str(exc)) from exc
            if "connect" in name or "network" in name or "curl" in name:
                raise AdapterNetworkError(str(exc)) from exc
            raise AdapterParseError(f"Ozon HTTP response could not be normalized: {exc}") from exc

        attempt = result.get("attempt") or {}
        status = int(attempt.get("status_code") or 0)
        if status == 404:
            raise AdapterNotFoundError()
        if status == 429:
            raise AdapterRateLimitedError()
        if status in {401, 407}:
            self.resolver.invalidate()
            raise AdapterAuthRequiredError(http_status=status)
        if attempt.get("blocked") or status in {403, 451}:
            raise AdapterBlockedError(http_status=status or None)
        if status != 200:
            raise AdapterNetworkError(f"Ozon HTTP request failed with status {status or 'unknown'}")
        sku = ozon_product_id(request.url)
        if result.get("product_id") != sku:
            raise AdapterParseError("Ozon returned a different product card", http_status=200)

        card = result.get("card") or {}
        outcome = result.get("card_outcome")
        price = result.get("price_kzt")
        source = result.get("price_source")
        out_of_stock = outcome == "out_of_stock"
        if outcome == "not_found":
            raise AdapterNotFoundError("Ozon says this exact product page does not exist")
        if out_of_stock:
            price = None
            source = "webOutOfStock"
        elif (
            not result.get("ok")
            or not isinstance(source, str)
            or not source.lower().startswith("webprice")
            or not isinstance(price, int)
            or isinstance(price, bool)
            or price <= 0
        ):
            message = {
                "route_changed": "Ozon redirected away from the pinned product card",
                "no_page_json": "Ozon returned no JSON for the pinned product card",
            }.get(outcome, "Ozon returned no confirmed KZT price for the exact card")
            raise AdapterParseError(message, http_status=200)

        seller_name = str(card.get("seller_name") or "").strip() or None
        return NormalizedOffer(
            supplier_product_id=request.supplier_product_id,
            price=None if out_of_stock else Decimal(price),
            old_price=None,
            available=not out_of_stock,
            stock=0 if out_of_stock else None,
            delivery_days=result.get("delivery_days"),
            seller=seller_name,
            adapter_schema_version=self.code,
            observed_at=datetime.now(UTC),
            currency="KZT",
            raw_metadata={
                "execution_surface": "local_http_agent",
                "source": f"product_page.{source}",
                "offer_sku": sku,
                "offer_product_url": request.url,
                "seller_id": card.get("seller_id"),
                "seller_name": seller_name,
                "product_id": sku,
                "read_only": True,
                "browser_used": False,
            },
        )

    def _fetch_sync(self, url: str) -> dict[str, Any]:
        sku = ozon_product_id(url)
        if sku is None:
            raise AdapterParseError("Ozon monitoring requires a direct product card URL")
        client = OzonSessionHttpClient(self.resolver.resolve())
        try:
            return self._with_retries(lambda: client.product_page_price(url, sku, exact_monitor_card=True))
        finally:
            client.close()

    @staticmethod
    def _with_retries(fetcher: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        transient_statuses = {408, 425, 500, 502, 503, 504, 520, 521, 522, 523, 524, 530}
        for attempt in range(3):
            try:
                result = fetcher()
            except Exception as exc:
                name = type(exc).__name__.casefold()
                transient = any(
                    marker in name
                    for marker in ("timeout", "connect", "network", "curl", "request")
                )
                if not transient or attempt == 2:
                    raise
                time.sleep(0.5 * (2 ** attempt))
                continue
            status = int((result.get("attempt") or {}).get("status_code") or 0)
            if status not in transient_statuses:
                return result
            if attempt < 2:
                time.sleep(0.5 * (2 ** attempt))
        return result

    @staticmethod
    def _validate_url(url: str) -> None:
        parsed = urlparse(url)
        host = (parsed.hostname or "").casefold()
        if parsed.scheme != "https" or not (
            host in {"ozon.ru", "ozon.kz"} or host.endswith(".ozon.ru") or host.endswith(".ozon.kz")
        ):
            raise ValueError("Ozon HTTP adapter accepts only HTTPS ozon.ru/ozon.kz URLs")
