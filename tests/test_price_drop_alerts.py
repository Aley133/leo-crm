from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.models import OutboxEvent, Product
from backend.app.monitoring import MonitorStatus, MonitorTarget
from backend.app.ozon_monitor_offer import OZON_EXACT_CARD_VERSION
from backend.app.observation_engine import record_successful_observation
from backend.app.price_drop_alerts import PRICE_DROP_EVENT_TYPE
from backend.app.supplier_adapters.base import NormalizedOffer
from backend.app.suppliers import ProductBinding, Supplier, SupplierProduct


CARD_URL = "https://www.ozon.kz/product/price-drop-123456789/"
STARTED_AT = datetime(2026, 7, 29, 10, 0, tzinfo=UTC)


def _seed_target(
    session: Session,
    *,
    price_alert_enabled: bool = True,
    threshold_percent: int = 50,
) -> tuple[MonitorTarget, SupplierProduct]:
    product = Product(
        kaspi_product_id="PRICE-DROP-001",
        merchant_sku="SKU-DROP-001",
        name="Выгодный товар",
        sudden_price_alert_enabled=price_alert_enabled,
        sudden_price_alert_threshold_percent=threshold_percent,
    )
    supplier = Supplier(code="ozon", name="Ozon")
    session.add_all([product, supplier])
    session.flush()
    supplier_product = SupplierProduct(
        supplier_id=supplier.id,
        external_id="OZON-DROP-001",
        title="Выгодный товар на Ozon",
        url=CARD_URL,
    )
    session.add(supplier_product)
    session.flush()
    binding = ProductBinding(
        product_id=product.id,
        supplier_product_id=supplier_product.id,
        status="active",
        is_primary=True,
    )
    session.add(binding)
    session.flush()
    target = MonitorTarget(
        product_binding_id=binding.id,
        status=MonitorStatus.ACTIVE.value,
        interval_seconds=300,
        next_check_at=STARTED_AT,
        lease_owner="worker-alert",
        lease_token="lease-alert",
        lease_until=STARTED_AT + timedelta(hours=2),
    )
    session.add(target)
    session.commit()
    return target, supplier_product


def _record(
    session: Session,
    *,
    target: MonitorTarget,
    supplier_product: SupplierProduct,
    price: str,
    minute: int,
    available: bool | None = True,
    stock: int | None = 5,
    delivery_days: int = 2,
    seller_id: str = "1",
    adapter_version: str = OZON_EXACT_CARD_VERSION,
    source: str = "product_page.webPrice-123456789.finalPrice",
    offer_url: str = CARD_URL,
) -> None:
    observed_at = STARTED_AT + timedelta(minutes=minute)
    record_successful_observation(
        session,
        monitor_target_id=target.id,
        lease_token="lease-alert",
        adapter_code="ozon-browser-agent-v2",
        access_strategy="browser",
        started_at=observed_at,
        finished_at=observed_at + timedelta(seconds=2),
        offer=NormalizedOffer(
            supplier_product_id=supplier_product.id,
            price=Decimal(price),
            old_price=None,
            currency="KZT",
            available=available,
            stock=stock,
            delivery_days=delivery_days,
            seller="Ozon",
            adapter_schema_version=adapter_version,
            raw_metadata={"source": source, "offer_sku": "123456789",
                          "offer_product_url": offer_url, "seller_id": seller_id},
            observed_at=observed_at,
        ),
    )


def _alerts(session: Session) -> list[OutboxEvent]:
    return list(
        session.scalars(
            select(OutboxEvent)
            .where(OutboxEvent.event_type == PRICE_DROP_EVENT_TYPE)
            .order_by(OutboxEvent.created_at, OutboxEvent.id)
        ).all()
    )


def test_six_price_baseline_detects_a_sudden_ozon_drop(db_session: Session) -> None:
    target, supplier_product = _seed_target(db_session)
    for minute, price in enumerate(("3000", "3200", "3100", "2900", "2700", "3100")):
        _record(
            db_session,
            target=target,
            supplier_product=supplier_product,
            price=price,
            minute=minute,
        )

    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="1000",
        minute=6,
    )

    alerts = _alerts(db_session)
    assert len(alerts) == 1
    assert alerts[0].payload_json == {
        "version": 4,
        "supplier_product_id": supplier_product.id,
        "observation_id": alerts[0].payload_json["observation_id"],
        "baseline_price": "3050.00",
        "current_price": "1000.00",
        "drop_percent": "67.2",
        "threshold_percent": 50,
        "currency": "KZT",
        "baseline_sample_size": 6,
        "observed_at": (STARTED_AT + timedelta(minutes=6)).isoformat(),
        "product_id": alerts[0].payload_json["product_id"],
        "product_name": "Выгодный товар",
        "merchant_sku": "SKU-DROP-001",
        "kaspi_product_id": "PRICE-DROP-001",
        "supplier_code": "ozon",
        "supplier_name": "Ozon",
        "supplier_product_title": "Выгодный товар на Ozon",
        "supplier_product_url": CARD_URL,
        "binding_id": alerts[0].payload_json["binding_id"],
        "supplier_source_url": CARD_URL,
        "price_checked_at": (STARTED_AT + timedelta(minutes=6, seconds=2)).isoformat(),
        "supplier_seller": "Ozon",
        "ozon_offer_identity": ["123456789", "id:1"],
        "delivery_days": 2,
    }
    assert alerts[0].workspace_id == 1


def test_product_must_explicitly_opt_in_to_price_drop_alerts(
    db_session: Session,
) -> None:
    target, supplier_product = _seed_target(
        db_session,
        price_alert_enabled=False,
    )
    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="3000",
        minute=0,
    )
    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="1000",
        minute=1,
    )

    assert _alerts(db_session) == []


def test_drop_below_fifty_percent_does_not_alert(db_session: Session) -> None:
    target, supplier_product = _seed_target(db_session)
    for minute, price in enumerate(("3000", "3200", "3100", "2900", "2700", "3100")):
        _record(
            db_session,
            target=target,
            supplier_product=supplier_product,
            price=price,
            minute=minute,
        )

    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="1600",
        minute=6,
    )

    assert _alerts(db_session) == []


def test_exactly_fifty_percent_drop_alerts(db_session: Session) -> None:
    target, supplier_product = _seed_target(db_session)
    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="3000",
        minute=0,
    )
    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="1500",
        minute=1,
    )

    alerts = _alerts(db_session)
    assert len(alerts) == 1
    assert alerts[0].payload_json["drop_percent"] == "50.0"
    assert alerts[0].payload_json["threshold_percent"] == 50


def test_selected_twenty_percent_threshold_alerts_at_twenty_percent(
    db_session: Session,
) -> None:
    target, supplier_product = _seed_target(db_session, threshold_percent=20)
    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="3000",
        minute=0,
    )
    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="2400",
        minute=1,
    )

    alerts = _alerts(db_session)
    assert len(alerts) == 1
    assert alerts[0].payload_json["drop_percent"] == "20.0"
    assert alerts[0].payload_json["threshold_percent"] == 20


def test_selected_ten_percent_threshold_alerts_at_ten_percent(
    db_session: Session,
) -> None:
    target, supplier_product = _seed_target(db_session, threshold_percent=10)
    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="3000",
        minute=0,
    )
    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="2700",
        minute=1,
    )

    alerts = _alerts(db_session)
    assert len(alerts) == 1
    assert alerts[0].payload_json["drop_percent"] == "10.0"
    assert alerts[0].payload_json["threshold_percent"] == 10


def test_low_price_state_does_not_repeat_until_price_recovers(db_session: Session) -> None:
    target, supplier_product = _seed_target(db_session)
    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="3000",
        minute=0,
    )
    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="1000",
        minute=1,
    )
    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="1000",
        minute=2,
        delivery_days=3,
    )
    assert len(_alerts(db_session)) == 1

    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="3100",
        minute=3,
    )
    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="900",
        minute=4,
    )
    assert len(_alerts(db_session)) == 2


def test_unavailable_or_zero_stock_offer_does_not_alert(db_session: Session) -> None:
    target, supplier_product = _seed_target(db_session)
    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="3000",
        minute=0,
    )
    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="1000",
        minute=1,
        available=False,
    )
    _record(
        db_session,
        target=target,
        supplier_product=supplier_product,
        price="900",
        minute=2,
        available=True,
        stock=0,
    )

    assert _alerts(db_session) == []


def test_pinned_card_price_alert_ignores_cheaper_offers_and_legacy_baselines(db_session):
    target, supplier_product = _seed_target(db_session, threshold_percent=20)
    common = {"target": target, "supplier_product": supplier_product}
    _record(db_session, **common, price="37963", minute=0,
            adapter_version="ozon-http-session-v1", source="otherOffersFromSellers.webSellerList")
    _record(db_session, **common, price="12865", minute=1)
    _record(db_session, **common, price="5886", minute=2,
            adapter_version="ozon-http-session-v1", source="otherOffersFromSellers.webSellerList",
            offer_url="https://www.ozon.kz/product/other-987654321/")
    assert _alerts(db_session) == []

    _record(db_session, **common, price="9999", minute=3)
    event, = _alerts(db_session)
    assert event.payload_json["baseline_price"] == "12865.00"
    assert event.payload_json["current_price"] == "9999.00"
    assert event.payload_json["drop_percent"] == "22.3"
    assert event.payload_json["supplier_product_url"] == CARD_URL
    assert event.payload_json["ozon_offer_identity"] == ["123456789", "id:1"]


def test_switching_seller_does_not_compare_two_offers_on_the_pinned_card(db_session):
    target, supplier_product = _seed_target(db_session, threshold_percent=10)
    common = {"target": target, "supplier_product": supplier_product}
    _record(db_session, **common, price="12865", minute=0)
    _record(db_session, **common, price="5886", minute=1, seller_id="2")
    assert _alerts(db_session) == []

    _record(db_session, **common, price="4900", minute=2, seller_id="2")
    event, = _alerts(db_session)
    assert event.payload_json["baseline_price"] == "5886.00"
    assert event.payload_json["ozon_offer_identity"] == ["123456789", "id:2"]
