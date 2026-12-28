"""Identity of the Ozon card pinned to a supplier binding."""
from __future__ import annotations

import json

from tools.ozon_http.offer_routes import (
    ozon_product_id as ozon_product_id,
    same_ozon_out_of_stock_redirect as same_ozon_out_of_stock_redirect,
    same_ozon_product_route as same_ozon_product_route,
)


OZON_EXACT_CARD_VERSION = "ozon-http-exact-card-v2"


def ozon_exact_offer_identity(metadata: object, source_url: str) -> tuple[str, str] | None:
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return None
    if not isinstance(metadata, dict):
        return None
    sku = ozon_product_id(source_url)
    if (
        sku is None
        or metadata.get("offer_sku") != sku
        or metadata.get("offer_product_url") != source_url
        or not str(metadata.get("source") or "").lower().startswith("product_page.webprice")
    ):
        return None
    seller_id = str(metadata.get("seller_id") or "").strip()
    seller_name = " ".join(str(metadata.get("seller_name") or "").split()).casefold()
    seller = f"id:{seller_id}" if seller_id else f"name:{seller_name}" if seller_name else ""
    return sku, seller
