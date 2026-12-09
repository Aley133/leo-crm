from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from tools.kaspi_fast_dumping_scanner import inspect_kaspi_product
from tools.ozon_http.image_verify import ImageVerifier
from tools.ozon_http.matcher import build_search_queries, rank_product
from tools.ozon_http.resolver import (
    OzonSessionRefreshRequiredError,
    OzonSessionResolver,
)
from tools.ozon_http.session_client import OzonSessionHttpClient

from .kaspi_search import KaspiProductSearch
from .exclusions import normalize_brand

if TYPE_CHECKING:
    from .kaspi_offer_creator import MerchantOfferApi


SellerCountResolver = Callable[[dict[str, Any], str, str, int], tuple[int | None, dict[str, Any]]]
OZON_SESSION_REJECTION_STATUSES = frozenset({401, 403, 451})


def _ozon_session_rejected(attempt: dict[str, Any] | None) -> bool:
    if not isinstance(attempt, dict):
        return False
    try:
        status = int(attempt.get("http_status") or attempt.get("status_code") or 0)
    except (TypeError, ValueError):
        status = 0
    if status in OZON_SESSION_REJECTION_STATUSES:
        return True
    # CAPTCHA/anti-bot pages can be returned with HTTP 200. A genuine rate
    # limit is transient and must not force the operator to replace cookies.
    return bool(attempt.get("blocked")) and status != 429


def _raise_ozon_session_refresh_required(
    attempts: list[dict[str, Any]],
    *,
    operation: str,
) -> None:
    rejected = [attempt for attempt in attempts if _ozon_session_rejected(attempt)]
    if not rejected:
        return
    statuses = sorted({
        str(attempt.get("http_status") or attempt.get("status_code") or "anti-bot")
        for attempt in rejected
    })
    raise OzonSessionRefreshRequiredError(
        "Ozon отклонил сохранённую HTTP-сессию при "
        f"{operation} (HTTP {', '.join(statuses)}). Требуется обновить Ozon-сессию."
    )


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return max(0, int(value))
    digits = "".join(character for character in str(value) if character.isdigit())
    return int(digits) if digits else None


def _rating(value: Any) -> float:
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return 0.0


def _resolve_kaspi_seller_count(
    product: dict[str, Any],
    city_id: str,
    zone_id: str,
    maximum_sellers: int,
) -> tuple[int | None, dict[str, Any]]:
    # Kaspi pages contain five offers per page. Reading one page beyond the
    # configured maximum is enough to distinguish "at most N" from "more than
    # N" without downloading an unbounded seller list. The search-card counter
    # is intentionally not trusted for admission because Kaspi can describe it
    # as either all offers or additional offers in different storefront shapes.
    max_pages = min(20, max(2, math.ceil((maximum_sellers + 1) / 5)))
    inspected = asyncio.run(
        inspect_kaspi_product(
            reference=str(product.get("kaspi_url") or product.get("master_sku") or ""),
            city_id=city_id,
            zone_id=zone_id,
            max_pages=max_pages,
        )
    )
    offers = inspected.get("offers") if isinstance(inspected.get("offers"), dict) else {}
    count = _count(offers.get("seller_count_scanned"))
    if count is None or count <= 0:
        return None, {"seller_count_source": "unavailable"}
    return count, {
        "seller_count_source": "kaspi_offer_pages",
        "seller_count_scanned": count,
        "top_offers": list(offers.get("top_offers") or [])[:10],
    }


def _image_urls(row: dict[str, Any]) -> list[str]:
    values = list(row.get("image_urls") or [])
    if row.get("image_url") and row["image_url"] not in values:
        values.insert(0, row["image_url"])
    return [str(value) for value in values if str(value).startswith("http")]


def _strictly_confirmed(candidate: dict[str, Any]) -> bool:
    return bool(
        candidate.get("match_status") == "CONFIRMED"
        and not candidate.get("hard_mismatch")
        and not candidate.get("brand_conflict")
        and not candidate.get("core_missing")
        and candidate.get("ozon_url")
    )


def _search_card_kzt_price(candidate: dict[str, Any]) -> tuple[int | None, str | None]:
    """Return only an explicitly parsed KZT price from an Ozon search card."""

    for field in ("effective_price_kzt", "price_kzt"):
        value = candidate.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value, field
    return None, None


def _attach_search_card_supplier_offer(candidate: dict[str, Any]) -> bool:
    """Use the exact card price when Ozon's other-sellers modal is unavailable."""

    price, field = _search_card_kzt_price(candidate)
    if price is None or field is None:
        return False
    candidate.update({
        "supplier_price_kzt": price,
        "supplier_url": candidate.get("ozon_url"),
        "supplier_offer_sku": candidate.get("sku"),
        "supplier_seller_name": candidate.get("seller_name"),
        "supplier_delivery_days": candidate.get("delivery_days"),
        "supplier_delivery_text": candidate.get("delivery_text"),
        "supplier_delivery_date": candidate.get("delivery_date"),
        "supplier_seller_rating": candidate.get("seller_rating"),
        "supplier_seller_reviews": candidate.get("seller_reviews"),
        "supplier_price_source": f"search_card.{field}",
    })
    candidate.setdefault("supplier_offer_count", 0)
    return True


def _attach_product_page_supplier_offer(
    client: OzonSessionHttpClient,
    candidate: dict[str, Any],
) -> bool:
    """Last fallback: read `webPrice` from the already matched exact card."""

    reader = getattr(client, "product_page_price", None)
    if not callable(reader) or not candidate.get("ozon_url"):
        return False
    try:
        detail = reader(str(candidate["ozon_url"]), candidate.get("sku"))
    except Exception as exc:
        candidate["product_page_price_error"] = f"{type(exc).__name__}: {exc}"[:500]
        return False
    price = detail.get("price_kzt")
    if not detail.get("ok") or not isinstance(price, int) or isinstance(price, bool) or price <= 0:
        return False
    candidate.update({
        "supplier_price_kzt": price,
        "supplier_url": candidate.get("ozon_url"),
        "supplier_offer_sku": candidate.get("sku") or detail.get("product_id"),
        "supplier_seller_name": candidate.get("seller_name") or "Ozon",
        "supplier_delivery_days": (
            detail.get("delivery_days")
            if detail.get("delivery_days") is not None
            else candidate.get("delivery_days")
        ),
        "supplier_delivery_text": detail.get("delivery_text") or candidate.get("delivery_text"),
        "supplier_delivery_date": detail.get("delivery_date") or candidate.get("delivery_date"),
        "supplier_seller_rating": candidate.get("seller_rating"),
        "supplier_seller_reviews": candidate.get("seller_reviews"),
        "supplier_price_source": f"product_page.{detail.get('price_source') or 'webPrice'}",
    })
    candidate.setdefault("supplier_offer_count", 0)
    return True


def _attach_lowest_supplier_offer(
    client: OzonSessionHttpClient,
    candidate: dict[str, Any],
) -> bool:
    """Attach the cheapest confirmed seller offer for one exact Ozon card."""

    try:
        detail = client.product_price_hints(str(candidate["ozon_url"]))
    except Exception as exc:
        candidate["supplier_lookup_error"] = f"{type(exc).__name__}: {exc}"[:500]
        return (
            _attach_search_card_supplier_offer(candidate)
            or _attach_product_page_supplier_offer(client, candidate)
        )
    offer = detail.get("cheaper_offer") or {}
    price = detail.get("cheaper_price_kzt")
    candidate["supplier_offer_count"] = detail.get("other_offer_count") or 0
    if not detail.get("ok") or not isinstance(price, int) or isinstance(price, bool) or price <= 0:
        return (
            _attach_search_card_supplier_offer(candidate)
            or _attach_product_page_supplier_offer(client, candidate)
        )
    candidate.update({
        "supplier_price_kzt": price,
        "supplier_url": offer.get("product_url") or candidate.get("ozon_url"),
        "supplier_offer_sku": offer.get("offer_sku") or candidate.get("sku"),
        "supplier_seller_name": offer.get("seller_name"),
        "supplier_delivery_days": (
            offer.get("delivery_days")
            if offer.get("delivery_days") is not None
            else candidate.get("delivery_days")
        ),
        "supplier_delivery_text": offer.get("delivery_text") or candidate.get("delivery_text"),
        "supplier_delivery_date": offer.get("delivery_date") or candidate.get("delivery_date"),
        "supplier_seller_rating": offer.get("seller_rating"),
        "supplier_seller_reviews": offer.get("seller_reviews"),
        "supplier_price_source": "otherOffersFromSellers.lowest_confirmed",
    })
    return True


def _product_id_from_ozon_url(url: str) -> str | None:
    path = urlsplit(str(url or "").strip()).path
    values = re.findall(r"\d{6,}", path)
    return values[-1] if values else None


def _exact_page_product_ids(
    requested_product_id: str | None,
    page_detail: dict[str, Any],
) -> list[str]:
    """Return only product ids proven by the exact page itself.

    Ozon may redirect an old/variant URL while rendering the selected offer
    under a different id in the exact page's ``webPrice`` widget.  Search and
    the seller modal then use that rendered id and return zero rows for the id
    left in the browser URL.  The widget is part of the exact page payload, so
    accepting its id does not substitute a similarly named search product.
    """

    values: list[str] = []

    def add(value: object) -> None:
        clean = str(value or "").strip()
        if clean.isdigit() and len(clean) >= 6 and clean not in values:
            values.append(clean)

    add(requested_product_id)
    card = page_detail.get("card") if isinstance(page_detail.get("card"), dict) else {}
    for source in (card.get("widget_key"), page_detail.get("price_source")):
        match = re.search(r"webprice-(\d{6,})(?:-|\.|$)", str(source or ""), re.I)
        if match:
            add(match.group(1))
    return values


def _manual_url_candidate(
    client: OzonSessionHttpClient,
    url: str,
    *,
    product_ids: list[str],
    need_delivery: bool,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Resolve the exact Ozon card so a manual URL still has a comparison photo."""

    slug = unquote(urlsplit(url).path.rstrip("/").split("/")[-1])
    slug = re.sub(r"-\d{6,}$", "", slug).replace("-", " ").strip()
    exact_ids = list(dict.fromkeys(
        str(value).strip() for value in product_ids if str(value).strip()
    ))
    exact_id_set = set(exact_ids)
    queries = [*exact_ids, *([slug] if slug else [])]
    attempts: list[dict[str, Any]] = []
    seen_queries: set[str] = set()
    first_match = None
    for query in queries:
        key = str(query).casefold()
        if key in seen_queries:
            continue
        seen_queries.add(key)
        result = client.search(str(query), page=1)
        attempt = result.get("attempt") or {}
        items = list(result.get("items") or [])
        attempts.append({
            "query": query,
            "http_status": attempt.get("status_code"),
            "blocked": bool(attempt.get("blocked")),
            "items": len(items),
        })
        for candidate in items:
            candidate_id = str(candidate.get("sku") or "").strip()
            candidate_url_id = _product_id_from_ozon_url(str(candidate.get("ozon_url") or ""))
            if exact_id_set.intersection({candidate_id, candidate_url_id}):
                days = candidate.get("delivery_days")
                if not need_delivery or (type(days) is int and 0 <= days <= 60):
                    return dict(candidate), attempts
                if first_match is None:
                    first_match = dict(candidate)
        if attempt.get("blocked"):
            break
    return first_match, attempts


def _best_ozon_match(
    client: OzonSessionHttpClient,
    product: dict[str, Any],
    *,
    max_queries: int,
    verifier: ImageVerifier | None,
) -> dict[str, Any]:
    merged: dict[str, dict[str, Any]] = {}
    attempts: list[dict[str, Any]] = []
    queries = build_search_queries(product, max_queries=max_queries)
    for query in queries:
        result = client.search(query, page=1)
        attempt = result.get("attempt") or {}
        attempts.append({
            "query": query,
            "http_status": attempt.get("status_code"),
            "blocked": bool(attempt.get("blocked")),
            "items": len(result.get("items") or []),
        })
        for item in result.get("items") or []:
            key = str(item.get("sku") or item.get("ozon_url") or "").strip()
            if key:
                merged.setdefault(key, dict(item))
        if attempt.get("blocked"):
            break

    ranked = rank_product(product, list(merged.values()))
    if verifier is not None:
        for candidate in ranked[:8]:
            if candidate.get("hard_mismatch"):
                continue
            visual = verifier.verify(_image_urls(product), _image_urls(candidate), max_pairs=6)
            candidate["image_match"] = visual
            if (
                visual.get("status") in {"CONFIRM", "SUPPORT"}
                and float(candidate.get("match_score") or 0) >= 0.66
                and not candidate.get("brand_conflict")
                and not candidate.get("core_missing")
            ):
                candidate["match_status"] = "CONFIRMED"
                candidate["match_score"] = min(1.0, float(candidate.get("match_score") or 0) + 0.08)
        ranked.sort(
            key=lambda x: (x.get("match_status") == "CONFIRMED", x.get("match_score") or 0),
            reverse=True,
        )

    confirmed = [candidate for candidate in ranked if _strictly_confirmed(candidate)]
    priced = [
        candidate
        for candidate in confirmed[:8]
        if _attach_lowest_supplier_offer(client, candidate)
    ]
    if priced:
        selected = min(
            priced,
            key=lambda candidate: (
                int(candidate.get("supplier_price_kzt") or 10**18),
                -float(candidate.get("match_score") or 0),
            ),
        )
        best = dict(selected)
        best["selection_reason"] = "lowest_price_across_strict_matches_and_sellers"
    else:
        best = dict(ranked[0]) if ranked else None
    if best:
        best["queries_tested"] = len(attempts)
        best["strict_candidates_checked"] = min(8, len(confirmed))
        best["priced_strict_candidates"] = len(priced)
        best["total_supplier_offers_checked"] = sum(
            int(candidate.get("supplier_offer_count") or 0)
            for candidate in confirmed[:8]
        )
    return {"best": best, "top_candidates": ranked[:5], "queries": attempts}


def discover_products(
    *,
    query: str,
    city_id: str,
    target_new: int,
    max_kaspi_scan: int,
    max_ozon_queries: int,
    image_verify: bool,
    excluded_brands: set[str] | None = None,
    existing_kaspi_ids: set[str] | None = None,
    merchant_catalog: "MerchantOfferApi | None" = None,
) -> dict[str, Any]:
    existing = {str(value) for value in (existing_kaspi_ids or set())}
    blocked_brands = {normalize_brand(value) for value in (excluded_brands or set()) if normalize_brand(value)}
    search = KaspiProductSearch(city_id)
    try:
        kaspi = search.search(query, sort="created-desc", limit=max_kaspi_scan, mode="brand")
    finally:
        search.close()
    crm_new = [row for row in kaspi.get("products") or [] if str(row.get("master_sku")) not in existing
               and normalize_brand(row.get("brand")) not in blocked_brands]
    merchant_results = (
        merchant_catalog.check_many([str(row.get("master_sku") or "") for row in crm_new], workers=6)
        if merchant_catalog is not None and crm_new
        else {}
    )
    eligible = [
        row for row in crm_new
        if not merchant_results.get(str(row.get("master_sku") or ""), {}).get("exists")
        and not merchant_results.get(str(row.get("master_sku") or ""), {}).get("error")
    ]

    profile = OzonSessionResolver().resolve()
    client = OzonSessionHttpClient(profile)
    verifier = ImageVerifier() if image_verify else None
    confirmed_rows: list[dict[str, Any]] = []
    review_rows: list[dict[str, Any]] = []
    lookup_errors: list[dict[str, str]] = []
    requested = max(1, int(target_new))
    # Do not stop after the first N Kaspi cards: the first rows can legitimately
    # have no exact Ozon twin. Keep scanning until N complete visual pairs are
    # found, with a bounded budget so one discovery job cannot hammer Ozon.
    match_attempt_limit = min(len(eligible), max(30, requested * 5))
    matched_products_checked = 0
    blocked_in_a_row = 0
    try:
        for product in eligible[:match_attempt_limit]:
            matched_products_checked += 1
            try:
                ozon = _best_ozon_match(client, product, max_queries=max_ozon_queries, verifier=verifier)
            except Exception as exc:
                lookup_errors.append({
                    "kaspi_product_id": str(product.get("master_sku") or ""),
                    "error": f"{type(exc).__name__}: {exc}"[:500],
                })
                continue
            best = ozon.get("best") or {}
            attempts = list(ozon.get("queries") or [])
            if attempts and all(bool(attempt.get("blocked")) for attempt in attempts):
                blocked_in_a_row += 1
            else:
                blocked_in_a_row = 0
            if blocked_in_a_row >= 2:
                _raise_ozon_session_refresh_required(
                    attempts,
                    operation="поиске карточек",
                )
            row = {
                "kaspi_product_id": str(product.get("master_sku") or ""),
                "merchant_sku": str(product.get("master_sku") or ""),
                "product_name": product.get("title"),
                "brand": product.get("brand"),
                "image_url": product.get("image_url"),
                "product_url": product.get("kaspi_url"),
                "page_visible_price_kzt": product.get("price_kzt"),
                "supplier_url": best.get("supplier_url") or best.get("ozon_url"),
                "supplier_price_kzt": best.get("supplier_price_kzt"),
                "supplier_delivery_days": best.get("supplier_delivery_days"),
                "supplier_delivery_text": best.get("supplier_delivery_text") or best.get("delivery_text"),
                "supplier_delivery_date": best.get("supplier_delivery_date") or best.get("delivery_date"),
                "supplier_offer_sku": best.get("supplier_offer_sku") or best.get("sku"),
                "supplier_seller_name": best.get("supplier_seller_name"),
                "supplier_seller_rating": best.get("supplier_seller_rating"),
                "supplier_seller_reviews": best.get("supplier_seller_reviews"),
                "supplier_product_title": best.get("title"),
                "supplier_image_url": best.get("image_url"),
                "supplier_image_urls": _image_urls(best),
                "supplier_rating": best.get("rating"),
                "supplier_reviews": best.get("reviews"),
                "supplier_offer_count": best.get("supplier_offer_count"),
                "supplier_price_source": best.get("supplier_price_source"),
                "selection_reason": best.get("selection_reason"),
                "match_status": best.get("match_status") or "NO_RESULT",
                "match_score": best.get("match_score"),
                "match_reasons": best.get("match_reasons") or [],
                "image_match": best.get("image_match") or {},
                "queries_tested": best.get("queries_tested") or len(ozon.get("queries") or []),
                "strict_candidates_checked": best.get("strict_candidates_checked") or 0,
                "priced_strict_candidates": best.get("priced_strict_candidates") or 0,
                "total_supplier_offers_checked": best.get("total_supplier_offers_checked") or 0,
                "offers": {"kaspi": product, "ozon": ozon},
            }
            complete_pair = bool(
                row["match_status"] == "CONFIRMED"
                and row["supplier_url"]
                and isinstance(row["supplier_price_kzt"], int)
                and row["supplier_price_kzt"] > 0
                and row["supplier_image_url"]
            )
            if complete_pair:
                confirmed_rows.append(row)
            else:
                review_rows.append(row)
            if len(confirmed_rows) >= requested or blocked_in_a_row >= 2:
                break
    finally:
        client.close()
        if verifier is not None:
            verifier.close()
    rows = (confirmed_rows + review_rows)[:requested]
    return {
        "mode": "full",
        "query": query,
        "rows": rows,
        "scanned": len(kaspi.get("products") or []),
        "excluded_existing_crm": len(kaspi.get("products") or []) - len(crm_new),
        "excluded_existing_merchant": sum(bool(value.get("exists")) for value in merchant_results.values()),
        "merchant_membership_errors": sum(bool(value.get("error")) for value in merchant_results.values()),
        "eligible_new": len(eligible),
        "match_attempt_limit": match_attempt_limit,
        "matched_products_checked": matched_products_checked,
        "confirmed_pairs": len(confirmed_rows),
        "manual_review_pairs": len(review_rows),
        "lookup_errors": lookup_errors[:12],
        "elapsed_ms": (kaspi.get("stats") or {}).get("elapsed_ms"),
        "browser_used": False,
    }


def discover_popular_products(
    *,
    query: str,
    city_id: str,
    zone_id: str,
    target_new: int,
    max_kaspi_scan: int,
    minimum_reviews: int = 50,
    minimum_price_kzt: int = 0,
    maximum_sellers: int = 5,
    excluded_brands: set[str] | None = None,
    existing_kaspi_ids: set[str] | None = None,
    merchant_catalog: "MerchantOfferApi | None" = None,
    seller_count_resolver: SellerCountResolver | None = None,
) -> dict[str, Any]:
    """Find proven Kaspi demand without attempting any automatic Ozon match."""

    # Kept in the public signature for compatibility with already queued jobs.
    # Popular discovery no longer treats this legacy value as a stop budget.
    del max_kaspi_scan
    requested = max(1, int(target_new))
    minimum_reviews = max(0, int(minimum_reviews))
    minimum_price_kzt = max(0, int(minimum_price_kzt))
    maximum_sellers = max(1, int(maximum_sellers))
    existing = {str(value) for value in (existing_kaspi_ids or set())}
    blocked_brands = {normalize_brand(value) for value in (excluded_brands or set()) if normalize_brand(value)}
    resolver = seller_count_resolver or _resolve_kaspi_seller_count
    rows: list[dict[str, Any]] = []
    lookup_errors: list[dict[str, str]] = []
    scanned_count = 0
    excluded_existing_crm = 0
    excluded_incomplete_cards = 0
    excluded_below_min_price = 0
    excluded_below_min_reviews = 0
    excluded_existing_merchant = 0
    merchant_membership_errors = 0
    review_filter_passed = 0
    eligible_new = 0
    sellers_checked = 0
    excluded_too_many_sellers = 0
    excluded_unknown_sellers = 0
    next_progress_at = 250

    def process_page(page_products: list[dict[str, Any]]) -> bool:
        nonlocal scanned_count
        nonlocal excluded_existing_crm, excluded_incomplete_cards
        nonlocal excluded_below_min_price, excluded_below_min_reviews
        nonlocal excluded_existing_merchant, merchant_membership_errors
        nonlocal review_filter_passed, eligible_new, sellers_checked
        nonlocal excluded_too_many_sellers, excluded_unknown_sellers
        nonlocal next_progress_at

        scanned_count += len(page_products)
        reviewed: list[dict[str, Any]] = []
        for product in page_products:
            product_id = str(product.get("master_sku") or "")
            if normalize_brand(product.get("brand")) in blocked_brands:
                continue
            if product_id in existing:
                excluded_existing_crm += 1
                continue
            if (
                not str(product.get("title") or "").strip()
                or not str(product.get("kaspi_url") or "").strip()
            ):
                excluded_incomplete_cards += 1
                continue
            price = _count(product.get("price_kzt"))
            if minimum_price_kzt > 0 and (price is None or price < minimum_price_kzt):
                excluded_below_min_price += 1
                continue
            if (_count(product.get("reviews")) or 0) < minimum_reviews:
                excluded_below_min_reviews += 1
                continue
            reviewed.append(product)

        review_filter_passed += len(reviewed)
        reviewed.sort(
            key=lambda product: (
                -(_count(product.get("reviews")) or 0),
                -_rating(product.get("rating")),
                _count(product.get("seller_count")) or 10**9,
                str(product.get("title") or "").casefold(),
            )
        )
        merchant_results = (
            merchant_catalog.check_many(
                [str(product.get("master_sku") or "") for product in reviewed],
                workers=6,
            )
            if merchant_catalog is not None and reviewed
            else {}
        )

        for product in reviewed:
            product_id = str(product.get("master_sku") or "")
            merchant_state = merchant_results.get(product_id, {})
            if merchant_state.get("exists"):
                excluded_existing_merchant += 1
                continue
            if merchant_state.get("error"):
                merchant_membership_errors += 1
                continue

            eligible_new += 1
            seller_count_hint = _count(product.get("seller_count"))
            # The storefront counter is not reliable enough for admission, but
            # a value already above the maximum is safe for early rejection:
            # whether it means all or additional offers, the limit is exceeded.
            if seller_count_hint is not None and seller_count_hint > maximum_sellers:
                excluded_too_many_sellers += 1
                continue
            sellers_checked += 1
            try:
                seller_count, seller_details = resolver(
                    product,
                    city_id,
                    zone_id,
                    maximum_sellers,
                )
            except Exception as exc:
                seller_count = None
                seller_details = {"seller_count_source": "error"}
                lookup_errors.append({
                    "kaspi_product_id": product_id,
                    "error": f"{type(exc).__name__}: {exc}"[:500],
                })
            if seller_count is None:
                excluded_unknown_sellers += 1
                continue
            if seller_count > maximum_sellers:
                excluded_too_many_sellers += 1
                continue

            kaspi_details = {
                **product,
                "seller_count": seller_count,
                **seller_details,
            }
            rows.append({
                "kaspi_product_id": product_id,
                "merchant_sku": product_id,
                "product_name": product.get("title"),
                "brand": product.get("brand"),
                "image_url": product.get("image_url"),
                "product_url": product.get("kaspi_url"),
                "page_visible_price_kzt": product.get("price_kzt"),
                "supplier_url": None,
                "supplier_price_kzt": None,
                "match_status": "NO_RESULT",
                "match_score": None,
                "offers": {
                    "kaspi": kaspi_details,
                    "discovery": {
                        "mode": "popular",
                        "minimum_reviews": minimum_reviews,
                        "minimum_price_kzt": minimum_price_kzt,
                        "maximum_sellers": maximum_sellers,
                        "reviews": _count(product.get("reviews")) or 0,
                        "rating": _rating(product.get("rating")),
                        "seller_count": seller_count,
                    },
                },
            })
            if len(rows) >= requested:
                break

        if scanned_count >= next_progress_at:
            print(
                f"Kaspi popular scan: checked={scanned_count}, "
                f"selected={len(rows)}/{requested}",
                flush=True,
            )
            next_progress_at = ((scanned_count // 250) + 1) * 250
        return len(rows) >= requested

    search = KaspiProductSearch(city_id)
    try:
        kaspi = search.search_until(
            query,
            sort="rating",
            mode="text",
            stop_after_page=process_page,
        )
    finally:
        search.close()

    search_stats = kaspi.get("stats") if isinstance(kaspi.get("stats"), dict) else {}
    target_reached = len(rows) >= requested
    search_stop_reason = str(search_stats.get("stop_reason") or "unknown")
    if target_reached:
        completion_reason = "target_reached"
    elif search_stop_reason in {
        "empty_page",
        "no_new_cards",
        "repeated_page",
        "results_http_400_after_success",
    }:
        completion_reason = "kaspi_results_exhausted"
    else:
        completion_reason = search_stop_reason

    return {
        "mode": "popular",
        "query": query,
        "rows": rows,
        "requested_results": requested,
        "found_results": len(rows),
        "result_shortfall": max(0, requested - len(rows)),
        "target_reached": target_reached,
        "scan_budget": None,
        "scan_mode": "until_target_or_kaspi_exhausted",
        "scanned": scanned_count,
        "available_matches": search_stats.get("available_matches"),
        "search_pages_requested": search_stats.get("pages_requested"),
        "search_pages_succeeded": search_stats.get("successful_pages"),
        "search_stop_reason": search_stop_reason,
        "completion_reason": completion_reason,
        "excluded_existing_crm": excluded_existing_crm,
        "excluded_incomplete_cards": excluded_incomplete_cards,
        "excluded_below_min_price": excluded_below_min_price,
        "excluded_below_min_reviews": excluded_below_min_reviews,
        "excluded_existing_merchant": excluded_existing_merchant,
        "merchant_membership_errors": merchant_membership_errors,
        "eligible_new": eligible_new,
        "review_filter_passed": review_filter_passed,
        "minimum_reviews": minimum_reviews,
        "minimum_price_kzt": minimum_price_kzt,
        "maximum_sellers": maximum_sellers,
        "seller_counts_checked": sellers_checked,
        "excluded_too_many_sellers": excluded_too_many_sellers,
        "excluded_unknown_sellers": excluded_unknown_sellers,
        "matched_products_checked": 0,
        "confirmed_pairs": 0,
        "manual_review_pairs": len(rows),
        "lookup_errors": lookup_errors[:12],
        "elapsed_ms": (kaspi.get("stats") or {}).get("elapsed_ms"),
        "browser_used": False,
    }


def validate_supplier_url(
    url: str,
    *,
    product: dict[str, Any] | None = None,
    allow_unconfirmed_delivery: bool = False,
) -> dict[str, Any]:
    """Validate an operator-selected Ozon card without changing its identity.

    A pasted URL is an explicit operator decision, so its public product ID is
    authoritative and can never be replaced by a search result.  Prefer the
    displayed page price; when that promo/selected price has no seller row,
    the exact-product seller modal may instead supply one complete KZT
    ``price + delivery`` pair.  Ozon does not always include delivery or
    gallery widgets in the product-page composer response, so the exact same
    public product ID may also backfill those missing fields from search.
    """

    profile = OzonSessionResolver().resolve()
    client = OzonSessionHttpClient(profile)
    product_id = _product_id_from_ozon_url(url)
    search_candidate: dict[str, Any] | None = None
    search_attempts: list[dict[str, Any]] = []
    exact_offer: dict[str, Any] | None = None
    exact_offer_replaces_page_price = False
    try:
        page_detail = client.product_page_price(url, product_id)
        page_attempt = page_detail.get("attempt") or {}
        _raise_ozon_session_refresh_required(
            [page_attempt],
            operation="чтении точной карточки",
        )
        page_card = page_detail.get("card") if isinstance(page_detail.get("card"), dict) else {}
        exact_product_ids = _exact_page_product_ids(product_id, page_detail)
        page_delivery_days = page_detail.get("delivery_days")
        page_delivery_valid = (
            isinstance(page_delivery_days, int)
            and not isinstance(page_delivery_days, bool)
            and 0 <= page_delivery_days <= 60
        )
        html_delivery_reader = getattr(client, "product_page_delivery_html", None)
        if not page_delivery_valid and callable(html_delivery_reader):
            try:
                html_delivery = html_delivery_reader(url)
            except Exception as exc:
                search_attempts.append({
                    "source": "exact_product_html",
                    "error": type(exc).__name__,
                    "items": 0,
                })
            else:
                html_attempt = html_delivery.get("attempt") or {}
                html_days = html_delivery.get("delivery_days")
                html_delivery_valid = (
                    html_delivery.get("ok")
                    and isinstance(html_days, int)
                    and not isinstance(html_days, bool)
                    and 0 <= html_days <= 60
                )
                search_attempts.append({
                    "source": "exact_product_html",
                    "http_status": html_attempt.get("status_code"),
                    "blocked": bool(html_attempt.get("blocked")),
                    "items": 1 if html_delivery_valid else 0,
                })
                _raise_ozon_session_refresh_required(
                    [html_attempt],
                    operation="чтении видимого срока точной карточки",
                )
                if html_delivery_valid:
                    page_detail["delivery_days"] = html_days
                    page_detail["delivery_text"] = html_delivery.get("delivery_text")
                    page_detail["delivery_date"] = html_delivery.get("delivery_date")
                    page_detail["delivery_source"] = "product_page_html"
                    page_delivery_days = html_days
                    page_delivery_valid = True
        page_has_image = bool(
            page_card.get("image_url") or page_card.get("image_urls")
        )
        if product_id and (not page_delivery_valid or not page_has_image):
            try:
                search_candidate, attempts = _manual_url_candidate(
                    client,
                    url,
                    product_ids=exact_product_ids,
                    need_delivery=not page_delivery_valid,
                )
                search_attempts.extend(attempts)
            except Exception as exc:
                search_attempts.append({
                    "query": product_id,
                    "error": type(exc).__name__,
                    "items": 0,
                })
        search_days = (search_candidate or {}).get("delivery_days")
        search_delivery_valid = (
            isinstance(search_days, int) and not isinstance(search_days, bool)
            and 0 <= search_days <= 60
        )
        # Monitoring reads this exact-product seller endpoint. Ozon can use a
        # seller-specific internal SKU both in ``sku`` and ``productLink``, so
        # neither value is guaranteed to equal the public id from the pasted
        # URL. The endpoint scope is the stable product identity check. Prefer
        # the seller whose price equals the page, but when Ozon exposes a promo
        # page price that is absent from the modal, take price and delivery
        # together from one modal seller exactly as monitoring does. Never mix
        # the page price with another seller's delivery promise.
        reader = getattr(client, "other_seller_offers", None)
        if exact_product_ids and not page_delivery_valid and not search_delivery_valid and callable(reader):
            for modal_query_id in exact_product_ids:
                try:
                    modal = reader(url, product_id=modal_query_id)
                except Exception as exc:
                    search_attempts.append({
                        "source": "exact_seller_offer",
                        "product_id": modal_query_id,
                        "error": type(exc).__name__,
                    })
                    continue
                attempt = modal.get("attempt") or {}
                modal_product_id = str(modal.get("product_id") or "").strip()
                exact_modal_scope = modal_product_id == modal_query_id
                modal_offers = [
                    offer
                    for offer in (modal.get("offers") or [])
                    if isinstance(offer, dict)
                ]
                page_price = page_detail.get("price_kzt")
                price_matches = [
                    offer
                    for offer in modal_offers
                    if offer.get("currency_code") == "KZT"
                    and offer.get("price_kzt") == page_price
                ]
                delivery_matches = [
                    offer
                    for offer in modal_offers
                    if isinstance(offer.get("delivery_days"), int)
                    and not isinstance(offer.get("delivery_days"), bool)
                    and 0 <= offer["delivery_days"] <= 60
                ]
                confirmed_matches = [
                    offer
                    for offer in price_matches
                    if isinstance(offer.get("delivery_days"), int)
                    and not isinstance(offer.get("delivery_days"), bool)
                    and 0 <= offer["delivery_days"] <= 60
                ]
                paired_offers = [
                    offer
                    for offer in delivery_matches
                    if offer.get("currency_code") == "KZT"
                    and isinstance(offer.get("price_kzt"), int)
                    and not isinstance(offer.get("price_kzt"), bool)
                    and offer["price_kzt"] > 0
                ]
                paired_offers.sort(key=lambda offer: (
                    offer["price_kzt"],
                    offer["delivery_days"],
                    -(float(offer.get("seller_rating") or 0)),
                ))
                search_attempts.append({
                    "source": "exact_seller_offer", "http_status": attempt.get("status_code"),
                    "product_id": modal_query_id,
                    "blocked": bool(attempt.get("blocked")),
                    "items": len(modal_offers),
                    "exact_scope": exact_modal_scope,
                    "price_matches": len(price_matches),
                    "delivery_matches": len(delivery_matches),
                    "confirmed_matches": len(confirmed_matches),
                    "paired_offers": len(paired_offers),
                })
                if (
                    modal.get("ok")
                    and attempt.get("status_code") == 200
                    and not attempt.get("blocked")
                    and exact_modal_scope
                ):
                    if confirmed_matches:
                        exact_offer = confirmed_matches[0]
                    elif paired_offers:
                        exact_offer = paired_offers[0]
                        exact_offer_replaces_page_price = True
                if exact_offer is not None:
                    break
    finally:
        client.close()

    price = page_detail.get("price_kzt")
    price_source = f"manual_product_page.{page_detail.get('price_source') or 'webPrice'}"
    if exact_offer_replaces_page_price and exact_offer is not None:
        price = exact_offer.get("price_kzt")
        price_source = "exact_seller_offer.webSellerList.price"
    if not isinstance(price, int) or isinstance(price, bool) or price <= 0:
        raise RuntimeError("По ссылке Ozon не найдена подтверждённая цена в KZT")
    card = dict(page_detail.get("card")) if isinstance(page_detail.get("card"), dict) else {}
    if search_candidate is not None:
        for field in ("title", "image_url", "rating", "reviews"):
            if card.get(field) in (None, "") and search_candidate.get(field) not in (None, ""):
                card[field] = search_candidate[field]
        if not card.get("image_urls") and search_candidate.get("image_urls"):
            card["image_urls"] = list(search_candidate["image_urls"])
    if not card.get("image_url") and card.get("image_urls"):
        card["image_url"] = card["image_urls"][0]

    delivery_days = page_detail.get("delivery_days")
    delivery_text = page_detail.get("delivery_text")
    delivery_date = page_detail.get("delivery_date")
    delivery_source = str(page_detail.get("delivery_source") or "product_page")
    if (
        (
            not isinstance(delivery_days, int)
            or isinstance(delivery_days, bool)
            or not 0 <= delivery_days <= 60
        )
        and search_candidate is not None
    ):
        candidate_delivery_days = search_candidate.get("delivery_days")
        if (
            isinstance(candidate_delivery_days, int)
            and not isinstance(candidate_delivery_days, bool)
            and 0 <= candidate_delivery_days <= 60
        ):
            delivery_days = candidate_delivery_days
            delivery_text = search_candidate.get("delivery_text")
            delivery_date = search_candidate.get("delivery_date")
            delivery_source = "exact_search_card"
    if exact_offer is not None:
        delivery_days = exact_offer["delivery_days"]
        delivery_text = exact_offer.get("delivery_text")
        delivery_date = exact_offer.get("delivery_date")
        delivery_source = "exact_seller_offer"
    delivery_error = None
    if (
        not isinstance(delivery_days, int)
        or isinstance(delivery_days, bool)
        or not 0 <= delivery_days <= 60
    ):
        _raise_ozon_session_refresh_required(
            search_attempts,
            operation="проверке поля «подтверждённая доставка»",
        )
        page_status = (page_detail.get("attempt") or {}).get("status_code") or "неизвестно"
        diagnostic_rows: list[str] = []
        for row in search_attempts:
            diagnostic = (
                f"{row.get('source') or 'поиск'}: "
                f"HTTP {row.get('http_status') or 'неизвестно'}, "
                f"карточек {row.get('items', 0)}"
            )
            if row.get("product_id"):
                diagnostic += f", ID {row['product_id']}"
            if "exact_scope" in row:
                diagnostic += (
                    f", точная выдача {'да' if row.get('exact_scope') else 'нет'}"
                    f", цена {row.get('price_matches', 0)}"
                    f", доставка {row.get('delivery_matches', 0)}"
                    f", подтверждено {row.get('confirmed_matches', 0)}"
                    f", цельных пар {row.get('paired_offers', 0)}"
                )
            if row.get("error"):
                diagnostic += f", {row['error']}"
            diagnostic_rows.append(diagnostic)
        diagnostics = "; ".join(diagnostic_rows)
        delivery_error = (
            "По точной ссылке Ozon не найдена подтверждённая доставка. "
            f"Страница: HTTP {page_status}; {diagnostics or 'дополнительных данных нет'}. "
            "Срок не сохранён: ни один источник не подтвердил доставку выбранной карточки."
        )
        if not allow_unconfirmed_delivery:
            raise RuntimeError(delivery_error)
        delivery_days = delivery_text = delivery_date = delivery_source = None
    exact_product_id = str(page_detail.get("product_id") or product_id or "").strip() or None
    return {
        "supplier_url": url,
        "supplier_price_kzt": price,
        "supplier_price_source": price_source,
        "supplier_delivery_days": delivery_days,
        "supplier_delivery_text": delivery_text,
        "supplier_delivery_date": delivery_date,
        "supplier_delivery_source": delivery_source,
        "supplier_delivery_error": delivery_error,
        "supplier_offer_sku": exact_product_id,
        "supplier_seller_name": str((exact_offer or {}).get("seller_name") or "Ozon"),
        "supplier_seller_rating": (exact_offer or {}).get("seller_rating"),
        "supplier_seller_reviews": (exact_offer or {}).get("seller_reviews"),
        "supplier_offer_count": 1,
        "supplier_product_title": card.get("title"),
        "supplier_image_url": card.get("image_url"),
        "supplier_image_urls": list(card.get("image_urls") or [])[:6],
        "supplier_rating": card.get("rating"),
        "supplier_reviews": card.get("reviews"),
        "match_status": "OPERATOR_CONFIRMED",
        "match_score": 1.0,
        "match_reasons": ["operator_selected_exact_url"],
        "image_match": {"status": "OPERATOR_CONFIRMED"},
        "search_attempts": search_attempts,
        "price_hint_error": None,
        "manual_override": True,
        "visual_review_required": False,
        "price_confirmed": True,
        "validated": delivery_error is None,
    }
