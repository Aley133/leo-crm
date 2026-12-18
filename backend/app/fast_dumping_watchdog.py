"""Report a live Fast Agent heartbeat with stale price-work claims."""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from html import escape

import httpx

from .db import SessionLocal
from .fast_dumping_agent_api import claim_stall_threshold, stalled_agent_workers
from .telegram_price_alerts import TelegramPriceAlertSettings, _send_telegram_message
from .workspace_models import Workspace


_LOGGER = logging.getLogger("uvicorn.error")
_POLL_SECONDS = 30
_REMINDER_INTERVAL = timedelta(hours=1)
_LANE_NAMES = {"scan": "сканирование", "offer": "кабинет Kaspi", "all": "общая очередь"}


def _workspace_name(workspace_id: int) -> str:
    with SessionLocal() as db:
        workspace = db.get(Workspace, workspace_id)
        return workspace.name if workspace else f"Магазин #{workspace_id}"


async def agent_watchdog_loop(stop_event: asyncio.Event) -> None:
    settings = TelegramPriceAlertSettings.from_environment()
    if settings is None:
        _LOGGER.warning("Fast Agent watchdog unavailable: Telegram configuration missing")
        return
    threshold = claim_stall_threshold()
    minutes = int(threshold.total_seconds() // 60)
    sent: dict[int, tuple[tuple[str, ...], datetime]] = {}
    async with httpx.AsyncClient(timeout=8) as client:
        while not stop_event.is_set():
            checked_at = datetime.now(UTC)
            stalled = stalled_agent_workers(checked_at=checked_at, threshold=threshold)
            sent = {workspace_id: value for workspace_id, value in sent.items() if workspace_id in stalled}
            for workspace_id, missing in stalled.items():
                previous = sent.get(workspace_id)
                if previous and previous[0] == missing and checked_at - previous[1] < _REMINDER_INTERVAL:
                    continue
                try:
                    name = await asyncio.to_thread(_workspace_name, workspace_id)
                    lanes = ", ".join(_LANE_NAMES[lane] for lane in missing)
                    await _send_telegram_message(
                        client,
                        settings=settings,
                        text=(
                            f"<b>Fast Dumping — {escape(name)}</b>\n"
                            f"Агент отправляет heartbeat. Больше {minutes} мин без claim: {lanes}.\n"
                            "Проверьте Fast Agent на Windows и дату последней записи в CRM."
                        ),
                    )
                    sent[workspace_id] = (missing, checked_at)
                    _LOGGER.warning("Fast Agent watchdog alerted workspace=%s lanes=%s", workspace_id, ",".join(missing))
                except Exception as exc:
                    _LOGGER.warning("Fast Agent watchdog failed workspace=%s type=%s", workspace_id, type(exc).__name__)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=_POLL_SECONDS)
            except asyncio.TimeoutError:
                pass
