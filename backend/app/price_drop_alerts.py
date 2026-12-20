from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC
from decimal import Decimal, ROUND_HALF_UP
from statistics import median

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .models import OutboxEvent, Product
from .ozon_monitor_offer import OZON_EXACT_CARD_VERSION, ozon_exact_offer_identity
from .monitoring import (
    MonitorAttempt,
    MonitorTarget,
    SupplierOfferObservation,
)
from .suppliers import ProductBinding, Supplier, SupplierProduct


PRICE_DROP_EVENT_TYPE = "supplier.price_drop_detected"
ALLOWED_PRICE_DROP_THRESHOLDS = frozenset({10, 20, 50})
DEFAULT_PRICE_DROP_THRESHOLD_PERCENT = 50
PRICE_BASELINE_WINDOW = 6


@dataclass(frozen=True, slots=True)
class PriceDropAlert:
    event_id: object
    supplier_product_id: int
    baseline_price: Decimal
    current_price: Decimal
    drop_percent: Decimal
    sample_size: int


def _historical_prices(
    session: Session,
    *,
    observation: SupplierOfferObservation,
    source_url: str,
    exact_identity: tuple[str, str] | None = None,
) -> list[Decimal]:
    currency_filter = (
        SupplierOfferObservation.currency.is_(None)
        if observation.currency is None
        else SupplierOfferObservation.currency == observation.currency
    )
    stmt = (
        select(SupplierOfferObservation.price, SupplierOfferObservation.raw_metadata)
        .where(
            SupplierOfferObservation.supplier_product_id == observation.supplier_product_id,
            SupplierOfferObservation.id != observation.id,
            SupplierOfferObservation.observed_at <= observation.observed_at,
            SupplierOfferObservation.price.is_not(None),
            SupplierOfferObservation.price > 0,
            or_(
                SupplierOfferObservation.available.is_(True),
                SupplierOfferObservation.available.is_(None),
            ),
            currency_filter,
        )
        .order_by(
            SupplierOfferObservation.observed_at.desc(),
            SupplierOfferObservation.id.desc(),
        )
        .limit(PRICE_BASELINE_WINDOW)
    )
    if exact_identity is not None:
        stmt = stmt.where(SupplierOfferObservation.adapter_schema_version == OZON_EXACT_CARD_VERSION)
    prices = []
    for price, metadata in session.execute(stmt):
        if exact_identity is not None and ozon_exact_offer_identity(metadata, source_url) != exact_identity:
            break
        prices.append(Decimal(str(price)))
    return prices


def _alert_context(
    session: Session,
    observation: SupplierOfferObservation,
) -> dict[str, object] | None:
    row = session.execute(
        select(
            SupplierProduct,
            Supplier,
            ProductBinding,
            Product,
            MonitorAttempt.finished_at,
        )
        .select_from(MonitorAttempt)
        .join(MonitorTarget, MonitorTarget.id == MonitorAttempt.monitor_target_id)
        .join(
            ProductBinding,
            ProductBinding.id == MonitorTarget.product_binding_id,
        )
        .join(Product, Product.id == ProductBinding.product_id)
        .join(
            SupplierProduct,
            SupplierProduct.id == ProductBinding.supplier_product_id,
        )
        .join(Supplier, Supplier.id == SupplierProduct.supplier_id)
        .where(
            MonitorAttempt.id == observation.monitor_attempt_id,
            SupplierProduct.id == observation.supplier_product_id,
        )
    ).one_or_none()
    if row is None:
        return None
    supplier_product, supplier, binding, product, checked_at = row
    checked_at = checked_at or observation.observed_at
    if checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=UTC)
    return {
        "price_drop_alert_enabled": product.sudden_price_alert_enabled,
        "price_drop_threshold_percent": (
            product.sudden_price_alert_threshold_percent
        ),
        "workspace_id": product.workspace_id,
        "product_id": product.id,
        "product_name": product.name,
        "merchant_sku": product.merchant_sku,
        "kaspi_product_id": product.kaspi_product_id,
        "supplier_code": supplier.code,
        "supplier_name": supplier.name,
        "supplier_product_title": supplier_product.title,
        "supplier_product_url": supplier_product.url,
        "binding_id": binding.id,
        "supplier_source_url": supplier_product.url,
        "price_checked_at": checked_at.isoformat(),
    }


def enqueue_price_drop_alert(
    session: Session,
    *,
    observation: SupplierOfferObservation,
) -> PriceDropAlert | None:
    """Create a transactional alert event for a new, available price cliff.

    The median of the six latest valid prices is used as the normal-price
    baseline. A low-price state emits only once: other observation changes at
    the same already-low price do not create repeated Telegram notifications.
    """
    if (
        observation.price is None
        or observation.price <= 0
        or observation.available is not True
        or observation.stock == 0
        or observation.currency is None
    ):
        return None

    context = _alert_context(session, observation)
    if context is None or not context.pop("price_drop_alert_enabled"):
        return None
    workspace_id = int(context.pop("workspace_id"))
    raw_threshold_percent = context.pop("price_drop_threshold_percent")
    threshold_percent = (
        int(raw_threshold_percent)
        if raw_threshold_percent in ALLOWED_PRICE_DROP_THRESHOLDS
        else DEFAULT_PRICE_DROP_THRESHOLD_PERCENT
    )

    source_url = str(context["supplier_source_url"])
    exact_identity = None
    if str(context["supplier_code"]).casefold() == "ozon":
        if observation.adapter_schema_version != OZON_EXACT_CARD_VERSION or observation.currency != "KZT":
            return None
        exact_identity = ozon_exact_offer_identity(observation.raw_metadata, source_url)
        if exact_identity is None:
            return None
    prices = _historical_prices(session, observation=observation, source_url=source_url, exact_identity=exact_identity)
    if not prices:
        return None

    current_price = Decimal(str(observation.price))
    baseline_price = Decimal(str(median(prices)))
    threshold = Decimal(threshold_percent) / Decimal("100")
    alert_price_ceiling = baseline_price * (Decimal("1") - threshold)
    if current_price > alert_price_ceiling:
        return None

    # The latest valid observation is the state transition guard. Once a price
    # is already in the alert zone, stock/delivery/seller changes must not spam
    # another notification. A recovery above the threshold arms the next drop.
    latest_price = prices[0]
    if latest_price <= alert_price_ceiling:
        return None

    drop_percent = (
        (baseline_price - current_price)
        / baseline_price
        * Decimal("100")
    ).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    event = OutboxEvent(
        workspace_id=workspace_id,
        aggregate_type="supplier_product",
        aggregate_id=str(observation.supplier_product_id),
        event_type=PRICE_DROP_EVENT_TYPE,
        idempotency_key=(
            f"supplier-price-drop:{observation.supplier_product_id}:"
            f"observation:{observation.id}"
        ),
        payload_json={
            "version": 4 if exact_identity is not None else 3,
            "supplier_product_id": observation.supplier_product_id,
            "observation_id": observation.id,
            "baseline_price": f"{baseline_price:.2f}",
            "current_price": f"{current_price:.2f}",
            "drop_percent": str(drop_percent),
            "threshold_percent": threshold_percent,
            "currency": observation.currency or "KZT",
            "baseline_sample_size": len(prices),
            "observed_at": observation.observed_at.isoformat(),
            **context,
            **({"ozon_offer_identity": list(exact_identity)} if exact_identity is not None else {}),
            "supplier_seller": observation.seller,
            "delivery_days": observation.delivery_days,
        },
    )
    session.add(event)
    session.flush()
    return PriceDropAlert(
        event_id=event.id,
        supplier_product_id=observation.supplier_product_id,
        baseline_price=baseline_price,
        current_price=current_price,
        drop_percent=drop_percent,
        sample_size=len(prices),
    )
