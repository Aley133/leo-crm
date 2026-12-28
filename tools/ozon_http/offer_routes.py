"""Identify Ozon product and sold-out routes in HTTP responses."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit


def _ozon_route_parts(url: str, *, composer_response: bool = False):
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not any(host == root or host.endswith("." + root) for root in ("ozon.kz", "ozon.ru")):
        return None
    if composer_response and not (parts.path.startswith("/product/") or parts.path.rstrip("/") == "/search"):
        routes = parse_qs(parts.query).get("url", [])
        if len(routes) != 1 or not routes[0].startswith("/") or routes[0].startswith("//"):
            return None
        return urlsplit(routes[0])
    return parts


def _ozon_product_route(url: str, *, composer_response: bool = False):
    parts = _ozon_route_parts(url, composer_response=composer_response)
    if parts is None:
        return None
    match = re.fullmatch(r"/product/(?:[^/]+-)?([0-9]+)/?", parts.path)
    return (match.group(1), parse_qs(parts.query)) if match else None


def ozon_product_id(url: str) -> str | None:
    route = _ozon_product_route(url)
    return route[0] if route else None


def same_ozon_product_route(request_url: str, response_url: str) -> bool:
    requested = _ozon_product_route(request_url)
    observed = _ozon_product_route(response_url, composer_response=True)
    if requested is None or observed is None or requested[0] != observed[0]:
        return False
    requested_params, observed_params = requested[1], observed[1]
    return all(requested_params[k] == observed_params.get(k)
               for k in ("seller", "sellerId", "seller_id", "sku") if k in requested_params)


def same_ozon_out_of_stock_redirect(request_url: str, response_url: str) -> bool:
    """Ozon can redirect a sold-out SKU to search with the original product ID."""
    requested = _ozon_product_route(request_url)
    observed = _ozon_route_parts(response_url, composer_response=True)
    if requested is None or observed is None or observed.path.rstrip("/") != "/search":
        return False
    sku, selectors = requested
    if any(key in selectors for key in ("seller", "sellerId", "seller_id", "sku")):
        return False
    return parse_qs(observed.query).get("product_id") == [sku]

