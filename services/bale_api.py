"""کلاینت حداقلی Bot API بله (فقط آدرس‌های پایهٔ بله از settings).

API مینی‌اپ برای ارسال پیام/فاکتور/فایل از این ماژول استفاده می‌کند تا به نمونهٔ telebot وابسته نباشد.
v5.0: همهٔ فراخوانی‌ها از bot_sender.gated می‌گذرند — همان گیت سراسری مسیر telebot:
نرخ زیر سقف بله + مدیریت 429 با retry_after + آمار مرکزی.
"""
from __future__ import annotations

import logging
import threading
from typing import Any

import requests

import bot_sender  # v5.0: گیت سراسری ارسال + مدیریت 429
import settings
from services.common import AppError

log = logging.getLogger("bale_api")
_session = requests.Session()
_me_lock = threading.Lock()
_me_cache: dict[str, Any] = {}


class BaleApiError(AppError):
    pass


# v5.1: کاربری که ربات را بلاک کرده — ارسال دوباره بی‌فایده است و باید
# یک‌بار علامت بخورد (blocked_bot=1) تا پخش/اعلان‌های بعدی دوباره سراغش نروند.
_BLOCKED_HINTS = ("bot was blocked", "user is deactivated", "chat not found", "bot was kicked")


def _url(method: str) -> str:
    return f"{settings.BALE_API_BASE}/bot{settings.BOT_TOKEN}/{method}"


def call(method: str, timeout: float = 20, files: dict | None = None,
         level: str | None = None, **params: Any) -> Any:
    if not settings.BOT_TOKEN:
        raise BaleApiError("BOT_NOT_CONFIGURED", "توکن ربات تنظیم نشده است.", 503)
    payload = {k: v for k, v in params.items() if v is not None}
    try:
        # v5.0: گیت سراسری — پیام‌سازها زیر سقف بله، 429 با retry_after تلاش مجدد می‌شود
        # v5.1: level=high برای پاسخ‌های تعاملی (مینی‌اپ) تا پشت پخش همگانی نمانند
        return bot_sender.gated(lambda: _raw_call(method, timeout, files, payload), method, payload,
                                level=level or bot_sender.HIGH)
    except bot_sender.RateLimited:
        # بودجهٔ انتظار تمام شد یا بله محدود کرده — خطای ۴۲۹ به کلاینت تا تلاش دوباره کند
        raise BaleApiError("BALE_RATE_LIMITED", "بله موقتاً محدود کرده است؛ چند لحظه بعد دوباره تلاش کنید.", 429) from None


def _raw_call(method: str, timeout: float, files: dict | None, payload: dict) -> Any:
    """درخواست واقعی HTTP — بدون گیت (فقط از داخل call از طریق bot_sender.gated صدا زده می‌شود)."""
    try:
        if files:
            resp = _session.post(_url(method), data=payload, files=files, timeout=timeout)
        else:
            resp = _session.post(_url(method), json=payload, timeout=timeout)
        try:
            data = resp.json()
        except ValueError:
            if resp.status_code != 429:
                raise
            data = {}  # A gateway can return HTTP 429 with only a Retry-After header.
    except (requests.RequestException, ValueError) as exc:
        log.warning("bale api %s failed: %s", method, exc.__class__.__name__)
        raise BaleApiError("BALE_UNAVAILABLE", "ارتباط با سرور بله برقرار نشد.", 502) from None
    if resp.status_code == 429 or (isinstance(data, dict) and str(data.get("error_code")) == "429"):
        info = data if isinstance(data, dict) else {}
        params = info.get("parameters")
        delay = bot_sender.retry_after_seconds(
            params.get("retry_after") if isinstance(params, dict) else None,
            resp.headers.get("Retry-After"),
        )
        raise bot_sender.RateLimited(delay, str(info.get("description", ""))[:120])
    if not data.get("ok"):
        desc = str(data.get("description", ""))[:200]
        low = desc.lower()
        if any(h in low for h in _BLOCKED_HINTS):
            # v5.1: ۴۰۳ تکرارشدنی نیست؛ کاربر را علامت بزن و سریع شکست بده
            log.info("bale api %s: recipient unavailable (%s)", method, desc)
            try:
                from services import db as _db

                chat = (payload or {}).get("chat_id")
                # v5.3: فقط متدهای ارسال — قبلاً getChat آواتار («chat not found») هم کاربر را
                # blocked_bot علامت می‌زد و او از پخش/اعلان‌ها حذف می‌شد.
                if chat is not None and method.startswith(("send", "copy", "forward")):
                    _db.execute("UPDATE users SET blocked_bot=1 WHERE user_id=?", (int(chat),))
            except Exception:
                pass
            raise BaleApiError("BOT_BLOCKED", "این کاربر ربات را بلاک کرده است؛ پیام تحویل داده نشد.", 409,
                               {"description": desc})
        log.warning("bale api %s error: %s", method, desc)
        raise BaleApiError("BALE_API_ERROR", "سرور بله درخواست را نپذیرفت.", 502, {"description": desc})
    return data.get("result")


def get_me() -> dict:
    with _me_lock:
        if not _me_cache:
            _me_cache.update(call("getMe") or {})
        return dict(_me_cache)


def bot_username() -> str:
    if settings.BOT_USERNAME:
        return settings.BOT_USERNAME
    try:
        return (get_me().get("username") or "").lstrip("@")
    except AppError:
        return ""


def send_message(chat_id: int, text: str, reply_markup: dict | None = None,
                 level: str | None = None, parse_mode: str | None = None) -> Any:
    """v5.3: parse_mode اختیاری — قبلاً متن‌های دارای *بولد* بدون parse_mode ارسال می‌شدند
    و کاربر ستاره/بک‌اسلش خام می‌دید (پیام ناشناس، اخطار، اعلان ماموریت و…)."""
    return call("sendMessage", chat_id=chat_id, text=text[:4096], reply_markup=reply_markup, level=level,
                parse_mode=parse_mode)


def escape_md(text: str | None) -> str:
    """Escape مارک‌داون legacy (هم‌سان bot_helpers.escape_md ربات)."""
    s = str(text or "")
    return s.replace("\\", "\\\\").replace("*", "\\*").replace("_", "\\_").replace("`", "\\`").replace("[", "\\[")


def send_invoice(chat_id: int, title: str, description: str, payload: str, amount_rial: int, label: str) -> Any:
    """همان الگوی sendInvoice ربات فعلی؛ مبلغ به ریال، provider_token = PROVIDER_TOKEN (WALLET-...)."""
    if not settings.PROVIDER_TOKEN:
        raise BaleApiError("PAYMENT_NOT_CONFIGURED", "درگاه پرداخت تنظیم نشده است.", 503)
    return call(
        "sendInvoice",
        chat_id=chat_id, title=title, description=description, payload=payload,
        provider_token=settings.PROVIDER_TOKEN, currency="IRR",
        prices=[{"label": label, "amount": int(amount_rial)}],
    )


def send_document(chat_id: int, path: str, filename: str, caption: str = "") -> Any:
    with open(path, "rb") as fh:
        return call("sendDocument", timeout=120, files={"document": (filename, fh)}, chat_id=str(chat_id), caption=caption[:1024])


def get_chat_member(chat_id: str | int, user_id: int) -> dict:
    return call("getChatMember", chat_id=chat_id, user_id=user_id) or {}


def get_chat(chat_id: str | int) -> dict:
    return call("getChat", chat_id=chat_id) or {}


def set_webhook(url: str) -> Any:
    return call("setWebhook", url=url)


def delete_webhook() -> Any:
    return call("deleteWebhook")
