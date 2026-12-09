from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import getpass
import gzip
import json
import os
import platform
import random
import re
import socket
import sys
import time
import traceback
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from tools.kaspi_fast_dumping_scanner import inspect_kaspi_product
from tools.kaspi_fast_dumping_http_auth import (
    HttpOtpKaspiMerchantSession as KaspiMerchantSession,
)
from tools.ozon_http import OzonSessionRefreshRequiredError, OzonSessionResolver
from tools.product_discovery.kaspi_offer_creator import MerchantOfferApi
from tools.product_discovery.market_watch import inspect_market_card
from tools.product_discovery.runtime import (
    discover_popular_products,
    discover_products,
    validate_supplier_url,
)
from tools.product_test_new_card import (
    create_new_card,
    map_new_card_category,
    prepare_new_card,
)


VERSION = "1.1.29"
AGENT_KIND = "product_test"
DEFAULT_API_URL = "https://leo-crm-api.onrender.com"
HEARTBEAT_SECONDS = 20
IDLE_POLL_SECONDS = 1.0
CRM_HTTP_TIMEOUT_SECONDS = 30
CRM_RETRY_ATTEMPTS = 4
CRM_BACKOFF_MAX_SECONDS = 60.0
SCAN_TIMEOUT_SECONDS = 180
LONG_JOB_TIMEOUT_SECONDS = 1800
POPULAR_DISCOVERY_TIMEOUT_SECONDS = 7200
KASPI_CONFIRMATION_ATTEMPTS = 180
KASPI_CONFIRMATION_POLL_SECONDS = 5.0
TRANSIENT_HTTP_STATUSES = {
    408,
    425,
    429,
    500,
    502,
    503,
    504,
    520,
    521,
    522,
    523,
    524,
    530,
}

_CRM_REQUEST_LOCK = asyncio.Lock()
_CRM_GATE_LOCK = Lock()
_CRM_FAILURE_COUNT = 0
_CRM_RETRY_NOT_BEFORE = 0.0
_RUNTIME_SID: dict[int, str] = {}
_RUNTIME_HTTP_COOKIE_STATE: dict[int, str] = {}
_INSTANCE_MUTEX_HANDLE: int | None = None


class CRMRequestError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


class AgentReconfigureRequired(RuntimeError):
    """Stop the process after invalid saved credentials were cleared."""


class DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _app_dir() -> Path:
    root = Path(os.getenv("APPDATA") or Path.home()) / "LEO CRM"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _config_path(workspace_id: int) -> Path:
    return _app_dir() / f"product_test_agent.workspace-{workspace_id}.json"


def _legacy_fast_config_path(workspace_id: int) -> Path:
    return _app_dir() / f"kaspi_fast_dumping_agent.workspace-{workspace_id}.json"


def _log_path(workspace_id: int | None = None) -> Path:
    suffix = f".workspace-{workspace_id}" if workspace_id else ""
    return _app_dir() / f"product_test_agent{suffix}.log"


def _log(message: str, *, workspace_id: int | None = None) -> None:
    timestamp = datetime.now(UTC).isoformat()
    try:
        with _log_path(workspace_id).open("a", encoding="utf-8") as stream:
            stream.write(f"[{timestamp}] {message}\n")
    except OSError:
        pass
    print(message, flush=True)


def _read_config(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError):
        return {}


def _load_config(workspace_id: int) -> dict:
    own = _read_config(_config_path(workspace_id))
    if own:
        return own
    # First launch is intentionally smooth: reuse the already encrypted Fast
    # Agent account settings, then persist an independent Product Test copy.
    return _read_config(_legacy_fast_config_path(workspace_id))


def _save_config(config: dict, workspace_id: int) -> None:
    allowed = {
        "api_url",
        "workspace_id",
        "agent_id",
        "merchant_uid",
        "store_id",
        "email",
        "service_token_dpapi",
        "password_dpapi",
        "mc_sid_dpapi",
        "kaspi_http_cookies_dpapi",
        "kaspi_api_token_dpapi",
    }
    payload = {key: value for key, value in config.items() if key in allowed}
    _config_path(workspace_id).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _protect_secret(value: str) -> str:
    if os.name != "nt":
        raise RuntimeError("Secure credential storage is available on Windows only")
    raw = value.encode("utf-8")
    buffer = ctypes.create_string_buffer(raw)
    source = DataBlob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    target = DataBlob()
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(source),
        ctypes.c_wchar_p("LEO Product Test Agent"),
        None,
        None,
        None,
        1,
        ctypes.byref(target),
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return base64.b64encode(ctypes.string_at(target.pbData, target.cbData)).decode("ascii")
    finally:
        ctypes.windll.kernel32.LocalFree(target.pbData)


def _unprotect_secret(value: str) -> str:
    if os.name != "nt":
        raise RuntimeError("Secure credential storage is available on Windows only")
    raw = base64.b64decode(value.encode("ascii"), validate=True)
    buffer = ctypes.create_string_buffer(raw)
    source = DataBlob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    target = DataBlob()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(source),
        None,
        None,
        None,
        None,
        1,
        ctypes.byref(target),
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(target.pbData, target.cbData).decode("utf-8")
    finally:
        ctypes.windll.kernel32.LocalFree(target.pbData)


def _prompt_text(prompt: str, *, secret: bool = False, multiline: bool = False) -> str:
    if os.name == "nt":
        try:
            from tkinter import Tk, simpledialog

            root = Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            value = simpledialog.askstring(
                "LEO Product Test Agent",
                prompt,
                show="*" if secret and not multiline else None,
                parent=root,
            )
            root.destroy()
            return (value or "").strip()
        except Exception:
            pass
    try:
        return (
            getpass.getpass(f"{prompt}: ").strip()
            if secret
            else input(f"{prompt}: ").strip()
        )
    except (EOFError, KeyboardInterrupt):
        return ""


def _show_message(title: str, message: str, *, error: bool = False) -> None:
    if os.name == "nt":
        try:
            from tkinter import Tk, messagebox

            root = Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            if error:
                messagebox.showerror(title, message, parent=root)
            else:
                messagebox.showinfo(title, message, parent=root)
            root.destroy()
            return
        except Exception:
            pass
    print(f"{title}: {message}", flush=True)


def _workspace_id(requested: int | None) -> int:
    raw: object | None = (
        requested
        or os.getenv("PRODUCT_TEST_WORKSPACE_ID")
        or os.getenv("KASPI_FAST_DUMPING_WORKSPACE_ID")
    )
    if raw in (None, ""):
        raw = _prompt_text("ID аккаунта CRM (1 — BARWORK, 3 — LeoXpress)")
    try:
        value = int(raw or 1)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Workspace ID должен быть целым числом") from exc
    if value < 1:
        raise RuntimeError("Workspace ID должен быть больше нуля")
    return value


def _plain_setting(
    config: dict,
    *,
    key: str,
    env_name: str,
    prompt: str,
    reconfigure: bool,
) -> str:
    value = str(os.getenv(env_name) or (None if reconfigure else config.get(key)) or "").strip()
    if not value:
        value = _prompt_text(prompt)
    if not value:
        raise RuntimeError(f"Не заполнено: {prompt}")
    config[key] = value
    return value


def _secret_setting(
    config: dict,
    *,
    key: str,
    env_name: str,
    prompt: str,
    reconfigure: bool,
) -> str:
    value = str(os.getenv(env_name) or "").strip()
    encrypted_key = f"{key}_dpapi"
    if not value and not reconfigure and os.name == "nt" and config.get(encrypted_key):
        try:
            value = _unprotect_secret(str(config[encrypted_key]))
        except Exception:
            value = ""
    if not value:
        value = _prompt_text(prompt, secret=True)
    if not value:
        raise RuntimeError(f"Не заполнено: {prompt}")
    if os.name == "nt":
        config[encrypted_key] = _protect_secret(value)
    return value


def _load_sid(config: dict, workspace_id: int) -> str | None:
    if os.name == "nt" and config.get("mc_sid_dpapi"):
        try:
            return _unprotect_secret(str(config["mc_sid_dpapi"]))
        except Exception:
            return None
    return _RUNTIME_SID.get(workspace_id)


def _save_sid(config: dict, workspace_id: int, sid: str) -> None:
    if os.name == "nt":
        config["mc_sid_dpapi"] = _protect_secret(sid)
        _save_config(config, workspace_id)
    else:
        _RUNTIME_SID[workspace_id] = sid


def _load_http_cookie_state(config: dict, workspace_id: int) -> str | None:
    if os.name == "nt" and config.get("kaspi_http_cookies_dpapi"):
        try:
            return _unprotect_secret(str(config["kaspi_http_cookies_dpapi"]))
        except Exception:
            return None
    return _RUNTIME_HTTP_COOKIE_STATE.get(workspace_id)


def _save_http_cookie_state(config: dict, workspace_id: int, state: str) -> None:
    if os.name == "nt":
        config["kaspi_http_cookies_dpapi"] = _protect_secret(state)
        _save_config(config, workspace_id)
    else:
        _RUNTIME_HTTP_COOKIE_STATE[workspace_id] = state


def _prompt_kaspi_otp(recipient: str) -> str:
    return _prompt_text(
        "Kaspi отправил 6-значный код на почту "
        f"{recipient}.\nВведите код; он не сохраняется в настройках"
    )


def _kaspi_api_token(config: dict, workspace_id: int) -> str:
    """Resolve the Product Import token only when a new-card job needs it."""

    value = str(os.getenv("KASPI_API_TOKEN") or "").strip()
    if not value and os.name == "nt" and config.get("kaspi_api_token_dpapi"):
        try:
            value = _unprotect_secret(str(config["kaspi_api_token_dpapi"]))
        except Exception:
            value = ""
    if not value:
        value = _prompt_text(
            "Kaspi API-токен для официального создания новых карточек",
            secret=True,
        )
    if not value:
        raise RuntimeError("Kaspi API-токен для новых карточек не настроен")
    if os.name == "nt":
        config["kaspi_api_token_dpapi"] = _protect_secret(value)
        _save_config(config, workspace_id)
    return value


def _acquire_single_instance(workspace_id: int) -> None:
    global _INSTANCE_MUTEX_HANDLE
    if os.name != "nt" or _INSTANCE_MUTEX_HANDLE is not None:
        return
    kernel32 = ctypes.windll.kernel32
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = (ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p)
    create_mutex.restype = ctypes.c_void_p
    handle = create_mutex(
        None,
        False,
        f"Local\\LEO-Product-Test-Agent-workspace-{workspace_id}",
    )
    if not handle:
        raise ctypes.WinError()
    if int(kernel32.GetLastError()) == 183:
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        raise RuntimeError(
            f"Product Test Agent для workspace {workspace_id} уже запущен. "
            "Используйте одно окно агента."
        )
    _INSTANCE_MUTEX_HANDLE = int(handle)


def _ensure_ozon_session(*, force_replace: bool = False) -> None:
    resolver = OzonSessionResolver()
    if not force_replace:
        try:
            resolver.resolve(validate=True)
            return
        except Exception:
            pass
    reason = (
        "Ozon отклонил текущую HTTP-сессию. "
        if force_replace
        else "Ozon HTTP-сессия не найдена или больше не действует. "
    )
    while True:
        curl_text = _prompt_text(
            reason
            + "Вставьте Copy as cURL (bash) любого Network-запроса выдачи "
            "Ozon, который возвращает карточки товаров (/search/ или /category/). "
            "Cookies останутся зашифрованы на этом компьютере.",
            multiline=True,
        )
        if not curl_text:
            raise RuntimeError("Ozon HTTP session не настроена")
        try:
            resolver.import_curl(curl_text, validate=True)
        except Exception as exc:
            print(f"Ozon HTTP session rejected: {type(exc).__name__}", flush=True)
            _show_message(
                "LEO Product Test Agent",
                "HTTP-сеанс Ozon не принят. Скопируйте GET-запрос page/json/v2 "
                "с карточками товаров со страницы без CAPTCHA и вставьте его ещё раз.\n\n"
                f"Причина: {exc}",
                error=True,
            )
            reason = "Предыдущий HTTP-сеанс не принят. "
            continue
        return


def _post_json(url: str, token: str, payload: dict) -> dict:
    request = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=CRM_HTTP_TIMEOUT_SECONDS) as response:
            raw = response.read()
            if response.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            body = raw.decode("utf-8")
            return json.loads(body) if body else {}
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raw_retry = exc.headers.get("Retry-After") if exc.headers else None
        try:
            retry_after = float(raw_retry) if raw_retry else None
        except (TypeError, ValueError):
            retry_after = None
        raise CRMRequestError(
            f"CRM returned HTTP {exc.code}: {body}",
            retryable=exc.code in TRANSIENT_HTTP_STATUSES,
            retry_after=retry_after,
        ) from exc
    except (URLError, TimeoutError) as exc:
        raise CRMRequestError(f"CRM is unavailable: {exc}", retryable=True) from exc


def _crm_gate_delay() -> float:
    with _CRM_GATE_LOCK:
        return max(0.0, _CRM_RETRY_NOT_BEFORE - time.monotonic())


def _record_crm_failure(retry_after: float | None) -> float:
    global _CRM_FAILURE_COUNT, _CRM_RETRY_NOT_BEFORE
    with _CRM_GATE_LOCK:
        _CRM_FAILURE_COUNT = min(10, _CRM_FAILURE_COUNT + 1)
        base = (
            min(CRM_BACKOFF_MAX_SECONDS, max(1.0, retry_after))
            if retry_after is not None
            else min(CRM_BACKOFF_MAX_SECONDS, float(2 ** (_CRM_FAILURE_COUNT - 1)))
        )
        delay = min(CRM_BACKOFF_MAX_SECONDS, base + random.uniform(0.0, min(1.0, base * 0.2)))
        _CRM_RETRY_NOT_BEFORE = max(_CRM_RETRY_NOT_BEFORE, time.monotonic() + delay)
        return delay


def _record_crm_success() -> None:
    global _CRM_FAILURE_COUNT, _CRM_RETRY_NOT_BEFORE
    with _CRM_GATE_LOCK:
        _CRM_FAILURE_COUNT = 0
        _CRM_RETRY_NOT_BEFORE = 0.0


async def _post_json_with_retry(
    url: str,
    token: str,
    payload: dict,
    *,
    operation: str,
) -> dict:
    async with _CRM_REQUEST_LOCK:
        last_error: Exception | None = None
        for attempt in range(CRM_RETRY_ATTEMPTS):
            delay = _crm_gate_delay()
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                result = await asyncio.to_thread(_post_json, url, token, payload)
                _record_crm_success()
                return result
            except CRMRequestError as exc:
                last_error = exc
                if not exc.retryable or attempt + 1 >= CRM_RETRY_ATTEMPTS:
                    raise
                await asyncio.sleep(_record_crm_failure(exc.retry_after))
        raise RuntimeError(f"{operation}: {last_error}")


def _agent_payload(agent_id: str, workspace_id: int, merchant_uid: str) -> dict:
    return {
        "agent_id": agent_id,
        "agent_kind": AGENT_KIND,
        "workspace_id": workspace_id,
        "hostname": socket.gethostname(),
        "platform": platform.platform(),
        "version": VERSION,
        "concurrency": 1,
        "merchant_uid": merchant_uid,
    }


def _is_rate_limited(exc: Exception) -> bool:
    text = f"{type(exc).__name__}: {exc}".casefold()
    return "429" in text or "too many requests" in text or "rate limit" in text


async def _execute_job(
    job: dict,
    *,
    merchant_session: KaspiMerchantSession,
    store_id: str,
    kaspi_api_token_provider=None,
) -> dict:
    job_type = str(job.get("job_type") or "inspect")
    options = job.get("options") if isinstance(job.get("options"), dict) else {}
    if job_type == "inspect" and options.get("manual_preorder"):
        creator = MerchantOfferApi(merchant_session, store_id=store_id,
                                  city_id=str(job.get("city_id") or "196220100"))
        reference = str(options.get("source_sku") or options.get("master_sku") or "")
        state = await asyncio.to_thread(creator.read_offer, reference)
        if state.found:
            master = str(state.master_sku or "")
            if not re.fullmatch(r"\d{5,18}", master):
                raise ValueError("Архивный SKU пока не привязан к карточке Kaspi")
            if not options.get("source_sku") and options.get("master_sku") and master != str(options["master_sku"]):
                raise ValueError("SKU в кабинете Kaspi связан с другой карточкой")
            # Archive membership is enough to restore an existing offer. It
            # must not depend on public offers being visible before activation.
            return {"kaspi_product_id": master,
                    "product_name": state.model or options.get("product_name") or f"Карточка Kaspi {master}",
                    "brand": state.brand, "image_url": state.image_url,
                    "catalog_state": state.dict()}
        if (not options.get("master_sku") or
            (options.get("source_sku") and options["source_sku"] != options["master_sku"])):
            raise ValueError("SKU не найден ни в продаже, ни в архиве текущего кабинета Kaspi")
        return await inspect_kaspi_product(
            reference=str(job.get("reference") or options["master_sku"]),
            city_id=str(job.get("city_id") or "196220100"),
            zone_id=str(job.get("zone_id") or "Magnum_ZONE1"))
    if job_type in {"discover", "discover_popular"}:
        merchant_catalog = MerchantOfferApi(
            merchant_session,
            store_id=store_id,
            city_id=str(job.get("city_id") or "196220100"),
        )
        if job_type == "discover_popular":
            return await asyncio.to_thread(
                discover_popular_products,
                query=str(job.get("reference") or ""),
                city_id=str(job.get("city_id") or "196220100"),
                zone_id=str(job.get("zone_id") or "Magnum_ZONE1"),
                target_new=int(options.get("target_new") or 10),
                max_kaspi_scan=int(options.get("max_kaspi_scan") or 200),
                minimum_reviews=int(options.get("minimum_reviews", 50)),
                minimum_price_kzt=int(options.get("minimum_price_kzt", 20_000)),
                maximum_sellers=int(options.get("maximum_sellers", 5)),
                excluded_brands=set(options.get("excluded_brands") or []),
                existing_kaspi_ids={str(value) for value in options.get("existing_kaspi_ids") or []},
                merchant_catalog=merchant_catalog,
            )
        return await asyncio.to_thread(
            discover_products,
            query=str(job.get("reference") or ""),
            city_id=str(job.get("city_id") or "196220100"),
            target_new=int(options.get("target_new") or 10),
            max_kaspi_scan=int(options.get("max_kaspi_scan") or 200),
            max_ozon_queries=int(options.get("max_ozon_queries") or 3),
            image_verify=bool(options.get("image_verify", True)),
            excluded_brands=set(options.get("excluded_brands") or []),
            existing_kaspi_ids={str(value) for value in options.get("existing_kaspi_ids") or []},
            merchant_catalog=merchant_catalog,
        )
    if job_type == "validate_supplier":
        return await asyncio.to_thread(
            validate_supplier_url,
            str(options.get("supplier_url") or ""),
            product=options.get("product") if isinstance(options.get("product"), dict) else None,
        )
    if job_type == "prepare_new_card":
        if kaspi_api_token_provider is None:
            raise RuntimeError("Kaspi API-токен для новых карточек недоступен")
        product_url = str(options.get("supplier_url") or job.get("reference") or "").strip()
        draft = await asyncio.to_thread(
            prepare_new_card,
            kaspi_api_token_provider(),
            product_url,
        )
        creator = MerchantOfferApi(
            merchant_session,
            store_id=store_id,
            city_id=str(job.get("city_id") or "196220100"),
        )
        official_sku = str(draft.get("sku") or "").strip()
        if not official_sku:
            raise RuntimeError("Не удалось определить Ozon SKU для новой карточки")
        merchant_state = await asyncio.to_thread(creator.read_offer, official_sku)
        if merchant_state.found:
            raise RuntimeError(
                f"Ozon SKU {official_sku} уже существует в Merchant Cabinet; повторный Product Import запрещён"
            )
        draft["merchant_state"] = merchant_state.dict()
        supplier = await asyncio.to_thread(
            validate_supplier_url, product_url, allow_unconfirmed_delivery=True
        )
        return {"draft": draft, "supplier": supplier}
    if job_type == "map_new_card_category":
        if kaspi_api_token_provider is None:
            raise RuntimeError("Kaspi API-токен для новых карточек недоступен")
        return await asyncio.to_thread(
            map_new_card_category,
            kaspi_api_token_provider(),
            category=str(options.get("category") or ""),
            characteristics=(
                list(options.get("characteristics") or [])
                if isinstance(options.get("characteristics"), list)
                else []
            ),
        )
    if job_type == "create_new_card":
        if kaspi_api_token_provider is None:
            raise RuntimeError("Kaspi API-токен для новых карточек недоступен")
        return await asyncio.to_thread(
            create_new_card,
            kaspi_api_token_provider(),
            options.get("draft") if isinstance(options.get("draft"), dict) else {},
            attempts=KASPI_CONFIRMATION_ATTEMPTS,
            poll_seconds=3.0,
        )
    if job_type == "confirm_new_card":
        creator = MerchantOfferApi(
            merchant_session,
            store_id=store_id,
            city_id=str(job.get("city_id") or "196220100"),
        )
        official_sku = str(options.get("official_sku") or "").strip()
        state = await asyncio.to_thread(creator.read_offer, official_sku)
        if not state.found or not state.master_sku:
            return {
                "result": "NEW_CARD_PENDING_MODERATION",
                "official_sku": official_sku,
                "catalog_state": state.dict(),
            }
        result = await asyncio.to_thread(
            creator.create_linked_offer,
            master_sku=state.master_sku,
            model=str(options["model"]),
            price=int(options["initial_price_kzt"]),
            stock=int(options["stock_count"]),
            preorder=max(1, int(options["preorder_days"])),
            live=True,
            attempts=KASPI_CONFIRMATION_ATTEMPTS,
            poll_seconds=KASPI_CONFIRMATION_POLL_SECONDS,
        )
        if result.get("result") not in {"CREATED_AND_VISIBLE", "ALREADY_EXISTS"}:
            raise RuntimeError(str(result.get("result") or "Kaspi offer was not confirmed"))
        after = result.get("after") or result.get("before") or {}
        if (
            not after.get("found")
            or int(after.get("price_kzt") or 0) != int(options["initial_price_kzt"])
            or int(after.get("stock_count") or 0) != int(options["stock_count"])
            or int(after.get("preorder_days") or 0) != max(1, int(options["preorder_days"]))
        ):
            raise RuntimeError("Kaspi ещё не подтвердил цену, остаток и предзаказ новой карточки")
        result["new_card_master_sku"] = state.master_sku
        result["official_sku"] = official_sku
        return result
    if job_type == "withdraw_preorder":
        creator = MerchantOfferApi(merchant_session, store_id=store_id,
            city_id=str(job.get("city_id") or "196220100"))
        return await asyncio.to_thread(creator.withdraw_offer,
            sku=str(options["merchant_sku"]), master_sku=str(options["master_sku"]))
    if job_type == "create_offer":
        creator = MerchantOfferApi(
            merchant_session,
            store_id=store_id,
            city_id=str(job.get("city_id") or "196220100"),
        )
        existing_options = ({"merchant_sku": options["merchant_sku"]}
                            if options.get("preorder_archive") and options.get("merchant_sku") else {})
        result = await asyncio.to_thread(
            creator.create_linked_offer,
            master_sku=str(options["master_sku"]),
            model=str(options["model"]),
            price=int(options["initial_price_kzt"]),
            stock=int(options["stock_count"]),
            preorder=int(options["preorder_days"]),
            live=True,
            attempts=KASPI_CONFIRMATION_ATTEMPTS,
            poll_seconds=KASPI_CONFIRMATION_POLL_SECONDS,
            **existing_options,
        )
        if result.get("result") not in {"CREATED_AND_VISIBLE", "ALREADY_EXISTS"}:
            raise RuntimeError(str(result.get("result") or "Kaspi offer was not confirmed"))
        after = result.get("after") or result.get("before") or {}
        if not after.get("found") or not after.get("price_kzt"):
            raise RuntimeError("Kaspi принял создание, но оффер с ценой ещё не появился")
        if (
            int(after.get("price_kzt") or 0) != int(options["initial_price_kzt"])
            or int(after.get("stock_count") or 0) != int(options["stock_count"])
            or int(after.get("preorder_days") or 0) != max(1, int(options["preorder_days"]))
        ):
            raise RuntimeError("Kaspi ещё не подтвердил цену, остаток и предзаказ созданного оффера")
        return result
    return await inspect_kaspi_product(
        reference=str(job.get("reference") or ""),
        city_id=str(job.get("city_id") or "196220100"),
        zone_id=str(job.get("zone_id") or "Magnum_ZONE1"),
    )


async def _run_job_with_retry(
    job: dict,
    *,
    merchant_session: KaspiMerchantSession,
    store_id: str,
    kaspi_api_token_provider=None,
    workspace_id: int | None = None,
) -> dict:
    job_type = str(job.get("job_type") or "inspect")
    timeout_seconds = (
        POPULAR_DISCOVERY_TIMEOUT_SECONDS
        if job_type == "discover_popular"
        else LONG_JOB_TIMEOUT_SECONDS
        if job_type in {"create_offer", "create_new_card", "confirm_new_card", "discover"}
        else SCAN_TIMEOUT_SECONDS
    )
    attempts = 3 if job_type in {"discover", "discover_popular", "inspect"} else 1
    session_refresh_attempt = 0
    while True:
        try:
            async with asyncio.timeout(timeout_seconds):
                for attempt in range(attempts):
                    try:
                        return await _execute_job(
                            job,
                            merchant_session=merchant_session,
                            store_id=store_id,
                            kaspi_api_token_provider=kaspi_api_token_provider,
                        )
                    except Exception as exc:
                        if isinstance(exc, OzonSessionRefreshRequiredError):
                            raise
                        if attempt + 1 >= attempts or not _is_rate_limited(exc):
                            raise
                        delay = min(15.0, 2.5 * (2 ** attempt))
                        await asyncio.sleep(delay + random.uniform(0.2, 0.8))
        except OzonSessionRefreshRequiredError:
            session_refresh_attempt += 1
            _log(
                "Ozon отклонил сохранённую сессию: ожидаю новый Copy as cURL "
                f"(попытка {session_refresh_attempt}) и затем повторю задание",
                workspace_id=workspace_id,
            )
            # The operator may need more than the job timeout to open Ozon and
            # copy the accepted request. Lease renewal remains active while the
            # local dialog is open, so the prompt deliberately lives outside
            # asyncio.timeout above.
            await asyncio.to_thread(_ensure_ozon_session, force_replace=True)


_OZON_SESSION_PREPARED = False


async def _prepare_ozon_job(job: dict) -> None:
    global _OZON_SESSION_PREPARED
    if job.get("job_type") in {"discover", "validate_supplier", "prepare_new_card"} and not _OZON_SESSION_PREPARED:
        await asyncio.to_thread(_ensure_ozon_session)
        _OZON_SESSION_PREPARED = True


async def _process_job(
    *,
    api_url: str,
    token: str,
    job: dict,
    agent_id: str,
    workspace_id: int,
    merchant_session: KaspiMerchantSession,
    store_id: str,
    kaspi_api_token_provider=None,
    identity: dict | None = None,
) -> None:
    job_id = int(job["id"])
    _log(
        f"Задание #{job_id}: {job.get('job_type') or 'inspect'}",
        workspace_id=workspace_id,
    )
    async def renew_lease() -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            try:
                await _post_json_with_retry(
                    f"{api_url}/api/product-test-agent/heartbeat",
                    token,
                    {**(identity or {}), "agent_id": agent_id, "workspace_id": workspace_id,
                     "agent_kind": AGENT_KIND, "job_id": job_id,
                     "lease_token": job["lease_token"], "version": VERSION},
                    operation=f"Продление задания #{job_id}",
                )
            except Exception as exc:
                _log(f"Продление задания #{job_id}: {exc}", workspace_id=workspace_id)

    lease_task = asyncio.create_task(renew_lease())
    try:
        # Ozon credential prompts must not delay the independent Kaspi market watch.
        # Lease renewal is already active while the operator configures Ozon.
        await _prepare_ozon_job(job)
        result = await _run_job_with_retry(
            job,
            merchant_session=merchant_session,
            store_id=store_id,
            kaspi_api_token_provider=kaspi_api_token_provider,
            workspace_id=workspace_id,
        )
        payload = {
            "agent_id": agent_id,
            "workspace_id": workspace_id,
            "lease_token": job["lease_token"],
            "status": "succeeded",
            "result": result,
        }
    except Exception as exc:
        payload = {
            "agent_id": agent_id,
            "workspace_id": workspace_id,
            "lease_token": job["lease_token"],
            "status": "failed",
            "result": {},
            "error_code": type(exc).__name__,
            "error_message": str(exc)[:4000],
        }
    except BaseException:
        lease_task.cancel()
        await asyncio.gather(lease_task, return_exceptions=True)
        raise
    try:
        completed = await _post_json_with_retry(
            f"{api_url}/api/product-test-agent/jobs/{job_id}/complete",
            token,
            {**payload, "compact_response": True},
            operation=f"Сохранение задания #{job_id}",
        )
    finally:
        lease_task.cancel()
        await asyncio.gather(lease_task, return_exceptions=True)
    _log(
        f"Задание #{job_id}: {(completed.get('job') or completed).get('status')}",
        workspace_id=workspace_id,
    )
    if payload.get("error_message"):
        _log(f"Причина #{job_id}: {payload['error_message']}", workspace_id=workspace_id)


def _confirm_and_clear_config(workspace_id: int, reason: str) -> bool:
    if os.name != "nt":
        return False
    try:
        from tkinter import Tk, messagebox

        root = Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        confirmed = messagebox.askyesno(
            "LEO Product Test Agent — настройки",
            (
                f"CRM отклонила настройки аккаунта {workspace_id}.\n\n{reason}\n\n"
                "Сбросить сохранённые данные Product Test Agent и пройти "
                "регистрацию заново? Настройки Fast Dumping Agent не изменятся."
            ),
            parent=root,
        )
        root.destroy()
    except Exception:
        return False
    if not confirmed:
        return False
    try:
        _config_path(workspace_id).unlink(missing_ok=True)
    except OSError:
        return False
    return True


async def main(
    *,
    once: bool = False,
    workspace_id: int | None = None,
    reconfigure: bool = False,
) -> int:
    selected_workspace = _workspace_id(workspace_id)
    _acquire_single_instance(selected_workspace)
    config = _load_config(selected_workspace)
    api_url = str(
        os.getenv("CRM_API_URL") or config.get("api_url") or DEFAULT_API_URL
    ).strip().rstrip("/")
    token = _secret_setting(
        config,
        key="service_token",
        env_name="CRM_SERVICE_TOKEN",
        prompt="SERVICE_API_TOKEN из Render",
        reconfigure=reconfigure,
    )
    previous_merchant_uid = str(config.get("merchant_uid") or "").strip()
    previous_email = str(config.get("email") or "").strip()
    merchant_uid = _plain_setting(
        config,
        key="merchant_uid",
        env_name="KASPI_MERCHANT_UID",
        prompt="Kaspi Merchant UID",
        reconfigure=reconfigure,
    )
    if reconfigure or (
        previous_merchant_uid and previous_merchant_uid != merchant_uid
    ):
        config.pop("mc_sid_dpapi", None)
        config.pop("kaspi_http_cookies_dpapi", None)
        _RUNTIME_SID.pop(selected_workspace, None)
        _RUNTIME_HTTP_COOKIE_STATE.pop(selected_workspace, None)
    store_id = _plain_setting(
        config,
        key="store_id",
        env_name="KASPI_STORE_ID",
        prompt="Kaspi Store ID",
        reconfigure=reconfigure,
    )
    email = _plain_setting(
        config,
        key="email",
        env_name="KASPI_LOGIN_EMAIL",
        prompt="Email Merchant Cabinet",
        reconfigure=reconfigure,
    )
    if previous_email and previous_email != email:
        config.pop("mc_sid_dpapi", None)
        config.pop("kaspi_http_cookies_dpapi", None)
        _RUNTIME_SID.pop(selected_workspace, None)
        _RUNTIME_HTTP_COOKIE_STATE.pop(selected_workspace, None)
    password = _secret_setting(
        config,
        key="password",
        env_name="KASPI_LOGIN_PASSWORD",
        prompt="Пароль Merchant Cabinet",
        reconfigure=reconfigure,
    )
    agent_id = str(
        os.getenv("PRODUCT_TEST_AGENT_ID")
        or config.get("agent_id")
        or f"product-test-{socket.gethostname()}-workspace-{selected_workspace}"
    ).strip()
    config.update(
        {
            "api_url": api_url,
            "workspace_id": selected_workspace,
            "agent_id": agent_id,
            "merchant_uid": merchant_uid,
            "store_id": store_id,
            "email": email,
        }
    )
    _save_config(config, selected_workspace)

    merchant_session = KaspiMerchantSession(
        workspace_id=selected_workspace,
        merchant_uid=merchant_uid,
        email=email,
        password=password,
        load_sid=lambda: _load_sid(config, selected_workspace),
        save_sid=lambda sid: _save_sid(config, selected_workspace, sid),
        load_cookie_state=lambda: _load_http_cookie_state(
            config,
            selected_workspace,
        ),
        save_cookie_state=lambda state: _save_http_cookie_state(
            config,
            selected_workspace,
            state,
        ),
        prompt_otp=_prompt_kaspi_otp,
        log=lambda message: _log(message, workspace_id=selected_workspace),
    )
    identity = _agent_payload(agent_id, selected_workspace, merchant_uid)
    try:
        await _post_json_with_retry(
            f"{api_url}/api/product-test-agent/heartbeat",
            token,
            {**identity, "status": "online"},
            operation="Подключение к CRM",
        )
    except CRMRequestError as exc:
        if (
            not reconfigure
            and any(marker in str(exc) for marker in ("HTTP 401", "HTTP 403", "HTTP 409", "HTTP 422"))
            and await asyncio.to_thread(
                _confirm_and_clear_config,
                selected_workspace,
                str(exc),
            )
        ):
            raise AgentReconfigureRequired(
                f"Настройки workspace {selected_workspace} сброшены; перезапустите Agent"
            ) from exc
        raise

    _log(
        f"LEO Product Test Agent {VERSION} · workspace {selected_workspace}",
        workspace_id=selected_workspace,
    )
    _log(
        "Единая очередь: существующая или новая карточка Kaspi → CRM → существующий Fast Dumping.",
        workspace_id=selected_workspace,
    )
    _log(
        "Вход Kaspi работает по чистому HTTP; при необходимости код из почты вводится локально.",
        workspace_id=selected_workspace,
    )
    if os.name == "nt" and not once:
        _show_message(
            "LEO Product Test Agent",
            "Агент подключён. Поиск и добавление тестовых товаров теперь "
            "работают отдельно от мониторинга и Быстрого демпинга. Не закрывайте окно.",
        )

    active_job = None

    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            if active_job is not None:
                continue  # The job's renewal also updates agent presence.
            try:
                await _post_json_with_retry(
                    f"{api_url}/api/product-test-agent/heartbeat",
                    token,
                    {**identity, "status": "online"},
                    operation="Heartbeat",
                )
            except Exception as exc:
                _log(f"Heartbeat: {exc}", workspace_id=selected_workspace)

    async def worker() -> int:
        nonlocal active_job
        while True:
            try:
                claim = await _post_json_with_retry(
                    f"{api_url}/api/product-test-agent/claim",
                    token,
                    identity,
                    operation="Получение задания Теста товаров",
                )
                job = claim.get("job")
                if job:
                    active_job = job
                    await _process_job(
                        api_url=api_url,
                        token=token,
                        job=job,
                        identity=identity,
                        agent_id=agent_id,
                        workspace_id=selected_workspace,
                        merchant_session=merchant_session,
                        store_id=store_id,
                        kaspi_api_token_provider=lambda: _kaspi_api_token(
                            config,
                            selected_workspace,
                        ),
                    )
                    active_job = None
                    if once:
                        return 0
                    continue
                if once:
                    return 2
                await asyncio.sleep(
                    max(IDLE_POLL_SECONDS, float(claim.get("retry_after_seconds") or 1))
                )
            except AgentReconfigureRequired:
                raise
            except Exception as exc:
                active_job = None
                _log(f"Worker: {exc}", workspace_id=selected_workspace)
                if once:
                    return 1
                await asyncio.sleep(3)

    if once:
        return await worker()
    async def market_watch() -> None:
        # Separate coroutine, one Kaspi card at a time. Manual product tasks keep their queue.
        while True:
            try:
                claimed = await _post_json_with_retry(
                    f"{api_url}/api/product-test-agent/market-recovery/claim", token, identity,
                    operation="Получение карточки рынка Kaspi")
                card = claimed.get("card")
                if not card:
                    await asyncio.sleep(60)
                    continue
                try:
                    async with asyncio.timeout(180):
                        observed = await inspect_market_card(card)
                    result = {"status": "succeeded", **observed}
                except Exception as exc:
                    result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:1000]}
                await _post_json_with_retry(
                    f"{api_url}/api/product-test-agent/market-recovery/{card['id']}/complete", token,
                    {**identity, "lease_token": card["lease_token"], **result}, operation="Результат рынка Kaspi")
                await asyncio.sleep(2)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log(f"Рынок Kaspi: {exc}", workspace_id=selected_workspace)
                await asyncio.sleep(60)

    heartbeat_task = asyncio.create_task(heartbeat())
    market_task = asyncio.create_task(market_watch())
    try:
        return await worker()
    finally:
        heartbeat_task.cancel()
        market_task.cancel()
        await asyncio.gather(heartbeat_task, market_task, return_exceptions=True)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="LEO dedicated Product Test Agent")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--workspace-id", type=int)
    parser.add_argument("--reconfigure", action="store_true")
    return parser.parse_args()


if __name__ == "__main__":
    started = time.time()
    args = _parse_args()
    try:
        raise SystemExit(
            asyncio.run(
                main(
                    once=args.once,
                    workspace_id=args.workspace_id,
                    reconfigure=args.reconfigure,
                )
            )
        )
    except KeyboardInterrupt:
        _log(f"Агент остановлен через {int(time.time() - started)} сек.")
    except AgentReconfigureRequired as exc:
        _log(str(exc), workspace_id=args.workspace_id)
        _show_message(
            "LEO Product Test Agent — настройки сброшены",
            "Запустите Agent ещё раз и заново зарегистрируйте этот аккаунт.",
        )
        raise SystemExit(2)
    except Exception as exc:
        details = "".join(traceback.format_exception(exc)).strip()
        _log(details, workspace_id=args.workspace_id)
        _show_message(
            "LEO Product Test Agent — ошибка",
            f"{exc}\n\nПодробности: {_log_path(args.workspace_id)}",
            error=True,
        )
        if sys.stdin and sys.stdin.isatty():
            try:
                input("Нажмите Enter, чтобы закрыть окно...")
            except EOFError:
                pass
        raise SystemExit(1)
