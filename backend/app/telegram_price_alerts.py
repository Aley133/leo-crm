from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html import escape
from typing import Callable
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .cancelled_returns import ALERT as RETURN_ALERT, current_alert, alert_message
from .db import SessionLocal
from .market_recovery import EVENT_TYPE as MARKET_RECOVERY_EVENT, market_event_current, format_market_message
from .models import OutboxEvent, Product
from .monitoring import MonitorTarget, SupplierOfferObservation, SupplierOfferState
from .ozon_monitor_offer import OZON_EXACT_CARD_VERSION, ozon_exact_offer_identity
from .suppliers import ProductBinding, SupplierProduct
from .price_drop_alerts import (
    ALLOWED_PRICE_DROP_THRESHOLDS,
    DEFAULT_PRICE_DROP_THRESHOLD_PERCENT,
    PRICE_DROP_EVENT_TYPE,
)


PUBLISH_INTERVAL_SECONDS = 10
PUBLISH_BATCH_SIZE = 10
MAX_PRICE_ALERT_AGE = timedelta(minutes=30)
MAX_CONFIRMATION_AGE = timedelta(minutes=10)
SessionFactory = Callable[[], Session]
PRICE_ALERT_RUNTIME_STATUS: dict[str, object] = {
    "status": "starting",
    "configured": None,
    "last_cycle_at": None,
    "last_success_at": None,
    "last_error": None,
    "sent_count": 0,
    "failed_count": 0,
}


class TelegramDeliveryError(RuntimeError):
    """A sanitized Telegram failure that never exposes the bot token."""


@dataclass(frozen=True, slots=True)
class TelegramPriceAlertSettings:
    bot_token: str
    chat_id: str
    api_base_url: str = "https://api.telegram.org"

    @classmethod
    def from_environment(cls) -> TelegramPriceAlertSettings | None:
        bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        if not bot_token or not chat_id:
            return None
        api_base_url = (
            os.getenv("TELEGRAM_API_BASE_URL", "https://api.telegram.org")
            .strip()
            .rstrip("/")
        )
        return cls(
            bot_token=bot_token,
            chat_id=chat_id,
            api_base_url=api_base_url or "https://api.telegram.org",
        )


def price_alert_runtime_status() -> dict[str, object]:
    """Return safe publisher diagnostics without Telegram credentials."""

    return dict(PRICE_ALERT_RUNTIME_STATUS)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _money(value: object, currency: object) -> str:
    amount = Decimal(str(value))
    rendered = f"{amount:,.0f}".replace(",", " ")
    code = str(currency or "KZT").upper()
    symbol = {"KZT": "₸", "RUB": "₽"}.get(code, code)
    return f"{rendered} {symbol}"


def format_price_drop_message(payload: dict[str, object]) -> str:
    product_name = escape(str(payload.get("product_name") or "Товар"))
    supplier_name = escape(str(payload.get("supplier_name") or "Поставщик"))
    supplier_title = escape(str(payload.get("supplier_product_title") or product_name))
    normal_price = _money(payload["baseline_price"], payload.get("currency"))
    current_price = _money(payload["current_price"], payload.get("currency"))
    drop_percent = escape(str(payload.get("drop_percent") or "0"))
    url = escape(str(payload.get("supplier_product_url") or ""), quote=True)

    identity_parts: list[str] = []
    if payload.get("merchant_sku"):
        identity_parts.append(f"SKU: {escape(str(payload['merchant_sku']))}")
    if payload.get("kaspi_product_id"):
        identity_parts.append(f"Kaspi ID: {escape(str(payload['kaspi_product_id']))}")

    lines = [
        "🔥 <b>Резко упала закупочная цена</b>",
        "",
        f"<b>{product_name}</b>",
    ]
    if identity_parts:
        lines.append(" · ".join(identity_parts))
    lines.extend(
        [
            f"Поставщик: {supplier_name}",
            f"Обычная цена: <s>{normal_price}</s>",
            f"Сейчас: <b>{current_price}</b>",
            f"Снижение: <b>−{drop_percent}%</b>",
            f"Порог сигнала: {escape(str(payload.get('threshold_percent') or 50))}%",
            "",
            "Цена подтверждена повторной проверкой мониторинга.",
        ]
    )
    if payload.get("supplier_seller"):
        lines.append(f"Продавец: {escape(str(payload['supplier_seller']))}")
    if payload.get("delivery_days") is not None:
        lines.append(f"Доставка: {escape(str(payload['delivery_days']))} дн.")
    if payload.get("confirmed_at"):
        checked_at = _timestamp(payload.get("confirmed_at"))
        if checked_at is not None:
            local_time = checked_at.astimezone(ZoneInfo("Asia/Qyzylorda"))
            lines.append(f"Проверено: {local_time:%d.%m.%Y %H:%M} (Казахстан)")
    if url:
        lines.extend(["", f'<a href="{url}">Открыть товар у поставщика</a>'])
    if supplier_title != product_name:
        lines.extend(["", f"<i>Карточка поставщика: {supplier_title}</i>"])
    return "\n".join(lines)


def _timestamp(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _confirmed_offer(session: Session, payload: dict[str, object], *, now: datetime) -> tuple[str, str | None]:
    """Return ready, waiting or a suppression reason without supplier I/O.

    The normal next monitoring cycle must independently confirm this price.
    Unchanged offers update last_checked_at without creating an observation.
    """
    initial_check = _timestamp(payload.get("price_checked_at"))
    is_ozon = str(payload.get("supplier_code") or "").casefold() == "ozon"
    if payload.get("version") != (4 if is_ozon else 3) or initial_check is None:
        return "suppressed", "unverified legacy price alert"
    if now - initial_check > MAX_PRICE_ALERT_AGE or initial_check > now:
        return "suppressed", "price alert expired"
    row = session.execute(
        select(ProductBinding, MonitorTarget, SupplierProduct, SupplierOfferState)
        .join(MonitorTarget, MonitorTarget.product_binding_id == ProductBinding.id)
        .join(SupplierProduct, SupplierProduct.id == ProductBinding.supplier_product_id)
        .join(SupplierOfferState, SupplierOfferState.supplier_product_id == SupplierProduct.id)
        .where(
            ProductBinding.id == payload.get("binding_id"),
            ProductBinding.product_id == payload.get("product_id"),
            SupplierProduct.id == payload.get("supplier_product_id"),
        )
    ).one_or_none()
    if row is None:
        return "suppressed", "supplier source no longer matches"
    binding, target, supplier_product, state = row
    if binding.status not in {"active", "confirmed", "degraded"} or target.status != "active":
        return "suppressed", "supplier source disabled"
    if supplier_product.url != payload.get("supplier_source_url"):
        return "suppressed", "supplier link changed"
    try:
        price = Decimal(str(payload.get("current_price")))
    except Exception:
        return "suppressed", "invalid alert price"
    if (
        state.available is not True or state.stock == 0
        or state.price != price or state.currency != payload.get("currency")
        or state.seller != payload.get("supplier_seller")
    ):
        return "suppressed", "price or seller changed before confirmation"
    checked_at = _timestamp(state.last_checked_at)
    if checked_at is None or checked_at <= initial_check or now - checked_at > MAX_CONFIRMATION_AGE:
        return "waiting", None
    if is_ozon:
        if state.adapter_schema_version != OZON_EXACT_CARD_VERSION:
            return "suppressed", "Ozon price came from an unverified offer"
        metadata = session.scalar(
            select(SupplierOfferObservation.raw_metadata)
            .where(
                SupplierOfferObservation.supplier_product_id == supplier_product.id,
                SupplierOfferObservation.fingerprint == state.fingerprint,
                SupplierOfferObservation.adapter_schema_version == OZON_EXACT_CARD_VERSION,
            )
            .order_by(SupplierOfferObservation.observed_at.desc(), SupplierOfferObservation.id.desc())
            .limit(1)
        )
        identity = ozon_exact_offer_identity(metadata, supplier_product.url)
        if identity is None or list(identity) != payload.get("ozon_offer_identity"):
            return "suppressed", "Ozon card or seller changed before confirmation"
        payload["supplier_product_url"] = supplier_product.url
    payload["confirmed_at"] = checked_at.isoformat()
    payload["delivery_days"] = state.delivery_days
    return "ready", None


async def _send_telegram_message(
    client: httpx.AsyncClient,
    *,
    settings: TelegramPriceAlertSettings,
    text: str,
) -> None:
    response = await client.post(
        f"{settings.api_base_url}/bot{settings.bot_token}/sendMessage",
        json={
            "chat_id": settings.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
    )
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not response.is_success or body.get("ok") is not True:
        description = body.get("description") if isinstance(body, dict) else None
        reason = str(description or f"HTTP {response.status_code}")
        raise TelegramDeliveryError(f"Telegram отклонил уведомление: {reason}")


async def send_price_drop_message(
    client: httpx.AsyncClient,
    *,
    settings: TelegramPriceAlertSettings,
    payload: dict[str, object],
) -> None:
    await _send_telegram_message(
        client,
        settings=settings,
        text=format_price_drop_message(payload),
    )


def _pending_events(
    session_factory: SessionFactory,
    *,
    limit: int,
    include_all_workspaces: bool = False,
) -> list[tuple[object, dict[str, object]]]:
    with session_factory() as session:
        if include_all_workspaces:
            session.info["include_all_workspaces"] = True
        events = session.scalars(
            select(OutboxEvent)
            .where(
                OutboxEvent.event_type.in_([PRICE_DROP_EVENT_TYPE, MARKET_RECOVERY_EVENT, RETURN_ALERT]),
                OutboxEvent.published_at.is_(None),
            )
            .order_by(OutboxEvent.created_at.desc(), OutboxEvent.id.desc())
            .limit(limit)
        ).all()
        pending: list[tuple[object, dict[str, object]]] = []
        suppressed = False
        for event in events:
            payload = dict(event.payload_json)
            if event.event_type == RETURN_ALERT:
                if current_alert(session, payload):
                    pending.append((event.id, {**payload, "cancelled_return": True}))
                else:
                    event.published_at = datetime.now(UTC)
                    event.last_error = "suppressed: return already received or no longer cancelled"
                    suppressed = True
                continue
            if event.event_type == MARKET_RECOVERY_EVENT:
                if market_event_current(session, payload):
                    pending.append((event.id, {**payload, "market_recovery": True}))
                else:
                    event.published_at = datetime.now(UTC)
                    event.last_error = "suppressed: market opportunity no longer current"
                    suppressed = True
                continue
            product_id = payload.get("product_id")
            try:
                product = session.get(Product, int(product_id))
            except (TypeError, ValueError):
                product = None
            if product is not None and product.sudden_price_alert_enabled:
                raw_threshold_percent = int(
                    product.sudden_price_alert_threshold_percent
                    or DEFAULT_PRICE_DROP_THRESHOLD_PERCENT
                )
                threshold_percent = (
                    raw_threshold_percent
                    if raw_threshold_percent in ALLOWED_PRICE_DROP_THRESHOLDS
                    else DEFAULT_PRICE_DROP_THRESHOLD_PERCENT
                )
                try:
                    drop_percent = Decimal(str(payload.get("drop_percent")))
                except Exception:
                    drop_percent = Decimal("0")
                if drop_percent >= Decimal(threshold_percent):
                    confirmation, reason = _confirmed_offer(session, payload, now=datetime.now(UTC))
                    if confirmation == "ready":
                        pending.append((event.id, payload))
                    elif confirmation == "suppressed":
                        event.published_at = datetime.now(UTC)
                        event.last_error = f"suppressed: {reason}"
                        suppressed = True
                    continue
                event.published_at = datetime.now(UTC)
                event.last_error = (
                    "suppressed: product price alert threshold changed"
                )
                suppressed = True
                continue
            event.published_at = datetime.now(UTC)
            event.last_error = "suppressed: product price alert disabled"
            suppressed = True
        if suppressed:
            session.commit()
        return pending


def _return_alert_current(session_factory, payload, include_all_workspaces):
    with session_factory() as session:
        if include_all_workspaces:
            session.info["include_all_workspaces"] = True
        return current_alert(session, payload)


def _record_publish_result(
    session_factory: SessionFactory,
    *,
    event_id: object,
    error: str | None,
    include_all_workspaces: bool = False,
) -> None:
    with session_factory() as session:
        if include_all_workspaces:
            session.info["include_all_workspaces"] = True
        event = session.get(OutboxEvent, event_id)
        if event is None or event.published_at is not None:
            return
        event.publish_attempts = int(event.publish_attempts or 0) + 1
        event.last_error = error
        if error is None:
            event.published_at = datetime.now(UTC)
        session.commit()


async def publish_pending_price_alerts(
    *,
    settings: TelegramPriceAlertSettings,
    session_factory: SessionFactory = SessionLocal,
    client: httpx.AsyncClient | None = None,
    limit: int = PUBLISH_BATCH_SIZE,
    include_all_workspaces: bool = False,
) -> tuple[int, int]:
    events = await asyncio.to_thread(
        _pending_events,
        session_factory,
        limit=limit,
        include_all_workspaces=include_all_workspaces,
    )
    sent = 0
    failed = 0
    owns_client = client is None
    active_client = client or httpx.AsyncClient(timeout=15)
    try:
        for event_id, payload in events:
            try:
                if payload.get("cancelled_return"):
                    # Recheck immediately before delivery, after any earlier
                    # notifications in this batch have been sent.
                    valid = await asyncio.to_thread(
                        _return_alert_current, session_factory, payload, include_all_workspaces,
                    )
                    if not valid:
                        await asyncio.to_thread(_record_publish_result, session_factory,
                                                event_id=event_id, error=None,
                                                include_all_workspaces=include_all_workspaces)
                        continue
                    await _send_telegram_message(active_client, settings=settings, text=alert_message(payload))
                elif payload.get("market_recovery"):
                    await _send_telegram_message(active_client, settings=settings, text=format_market_message(payload))
                else:
                    await send_price_drop_message(active_client, settings=settings, payload=payload)
            except Exception as exc:
                failed += 1
                safe_error = (
                    f"{type(exc).__name__}: {exc}"
                    if isinstance(exc, TelegramDeliveryError)
                    else f"{type(exc).__name__}: Telegram delivery failed"
                )
                await asyncio.to_thread(
                    _record_publish_result,
                    session_factory,
                    event_id=event_id,
                    error=safe_error[:2000],
                    include_all_workspaces=include_all_workspaces,
                )
            else:
                sent += 1
                await asyncio.to_thread(
                    _record_publish_result,
                    session_factory,
                    event_id=event_id,
                    error=None,
                    include_all_workspaces=include_all_workspaces,
                )
    finally:
        if owns_client:
            await active_client.aclose()
    return sent, failed


async def price_alert_publisher_loop(stop_event: asyncio.Event) -> None:
    async with httpx.AsyncClient(timeout=15) as client:
        while not stop_event.is_set():
            settings = TelegramPriceAlertSettings.from_environment()
            if settings is None:
                PRICE_ALERT_RUNTIME_STATUS.update({
                    "status": "not_configured",
                    "configured": False,
                    "last_cycle_at": _now_iso(),
                    "last_error": "telegram_credentials_missing",
                })
            else:
                PRICE_ALERT_RUNTIME_STATUS.update({
                    "status": "running",
                    "configured": True,
                    "last_cycle_at": _now_iso(),
                })
                try:
                    sent, failed = await publish_pending_price_alerts(
                        settings=settings,
                        client=client,
                        include_all_workspaces=True,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # Individual errors are persisted on the outbox event. This
                    # outer guard keeps a transient database failure from killing
                    # the background publisher permanently and exposes a safe
                    # error class through /health.
                    PRICE_ALERT_RUNTIME_STATUS.update({
                        "status": "degraded",
                        "last_cycle_at": _now_iso(),
                        "last_error": type(exc).__name__,
                    })
                else:
                    PRICE_ALERT_RUNTIME_STATUS["sent_count"] = (
                        int(PRICE_ALERT_RUNTIME_STATUS["sent_count"]) + sent
                    )
                    PRICE_ALERT_RUNTIME_STATUS["failed_count"] = (
                        int(PRICE_ALERT_RUNTIME_STATUS["failed_count"]) + failed
                    )
                    PRICE_ALERT_RUNTIME_STATUS.update({
                        "status": "degraded" if failed else "running",
                        "last_cycle_at": _now_iso(),
                        "last_success_at": (
                            _now_iso()
                            if sent
                            else PRICE_ALERT_RUNTIME_STATUS["last_success_at"]
                        ),
                        "last_error": (
                            f"{failed} telegram notification(s) failed"
                            if failed
                            else None
                        ),
                    })
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=PUBLISH_INTERVAL_SECONDS,
                )
            except TimeoutError:
                continue
