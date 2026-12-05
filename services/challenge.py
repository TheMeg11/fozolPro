"""Shared challenge scheduling/state for the inline bot and mini-app.

Writes are atomic in SQLite. Every run has an opaque ID, so an old broadcast
cannot resume after cancellation followed by creation of another challenge.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

from services import db
from services.common import AppError, TEHRAN

FMT = "%Y-%m-%d %H:%M:%S"


def normalize_start_time(value: str = "00:00") -> str:
    value = str(value).strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
        raise AppError("VALIDATION_ERROR", "ساعت شروع را به شکل HH:MM وارد کنید؛ مثلاً ۲۱:۳۰.", 422)
    hour, minute = map(int, value.split(":"))
    if hour > 23 or minute > 59:
        raise AppError("VALIDATION_ERROR", "ساعت شروع باید بین ۰۰:۰۰ و ۲۳:۵۹ باشد.", 422)
    return value


def normalize_start_day(value, current: datetime = None) -> str:
    """روز شروع چالش → تاریخ میلادی ISO (YYYY-MM-DD) به وقت تهران.

    ورودی پذیرفته‌شده (ارقام فارسی/لاتین):
      - «۱»، «۲» … : چند روز بعد از امروز (۱ = فردا — پیش‌فرض رفتار قدیمی)
      - تاریخ شمسی «۱۴۰۴/۰۹/۱۴» یا «1404-09-14»
      - تاریخ میلادی «2026-12-05»
    خطا می‌دهد اگر روز در گذشته باشد.
    """
    from datetime import date as _date
    import jdatetime

    now_teh = (current if current is not None else datetime.now(timezone.utc)).astimezone(TEHRAN)
    s = str(value or "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    if not s:
        raise AppError("VALIDATION_ERROR", "روز شروع را وارد کنید؛ نمونه: ۱ (فردا) یا ۱۴۰۴/۰۹/۱۴.", 422)

    target = None
    if re.fullmatch(r"[0-9]{1,3}", s):
        n = int(s)
        if not (1 <= n <= 365):
            raise AppError("VALIDATION_ERROR", "تعداد روز بعد باید بین ۱ تا ۳۶۵ باشد (۱ = فردا).", 422)
        target = (now_teh + timedelta(days=n)).date()
    else:
        m = re.fullmatch(r"([0-9]{4})[/\-\.]([0-9]{1,2})[/\-\.]([0-9]{1,2})", s)
        if not m:
            raise AppError("VALIDATION_ERROR",
                           "روز شروع را با عدد (۱ = فردا) یا تاریخ شمسی مثل ۱۴۰۴/۰۹/۱۴ وارد کنید.", 422)
        y, mo, d = (int(x) for x in m.groups())
        try:
            if y > 1700:  # میلادی
                target = _date(y, mo, d)
            else:  # شمسی
                target = jdatetime.date(y, mo, d).togregorian()
        except ValueError:
            raise AppError("VALIDATION_ERROR", "تاریخ واردشده معتبر نیست.", 422)

    if target < now_teh.date():
        raise AppError("VALIDATION_ERROR", "روز شروع در گذشته است؛ امروز یا روزهای بعد را انتخاب کنید.", 422)
    return target.isoformat()


def window(current: datetime, hours: int, start_time: str = "00:00", start_day: str = None):
    """پنجرهٔ زمانی چالش.

    start_day (اختیاری): تاریخ ISO روز شروع به وقت تهران؛ خالی = رفتار قدیمی (فردا).
    """
    hour, minute = map(int, normalize_start_time(start_time).split(":"))
    base = current.astimezone(TEHRAN).replace(hour=hour, minute=minute, second=0, microsecond=0)
    if start_day:
        try:
            day = datetime.strptime(str(start_day)[:10], "%Y-%m-%d").date()
        except ValueError:
            raise AppError("VALIDATION_ERROR", "روز شروع باید به شکل YYYY-MM-DD باشد.", 422)
        start = datetime.combine(day, base.time(), tzinfo=TEHRAN)
        if start < current.astimezone(TEHRAN).replace(second=0, microsecond=0):
            raise AppError("VALIDATION_ERROR", "روز/ساعت شروع در گذشته است؛ امروز (با ساعت آینده) یا بعدتر را انتخاب کنید.", 422)
    else:
        start = base + timedelta(days=1)
    end = start + timedelta(hours=int(hours))
    return (start.astimezone(timezone.utc).strftime(FMT),
            end.astimezone(timezone.utc).strftime(FMT), start, end)


def snapshot() -> dict:
    return {r["key"]: r["value"] for r in db.rows("SELECT key, value FROM settings WHERE key LIKE 'challenge_%'")}


def run_id(state: dict) -> str:
    # Existing scheduled challenges predate challenge_id; keep them operational.
    return state.get("challenge_id") or state.get("challenge_start_utc", "")


def _write(conn, values: dict) -> None:
    conn.executemany("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     [(k, str(v)) for k, v in values.items()])


def schedule(values: dict) -> str:
    token = uuid.uuid4().hex
    with db.tx() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='challenge_status'").fetchone()
        if row and row[0] in ("scheduled", "active"):
            raise AppError("BUSY", "یک چالش در جریان است؛ اول آن را لغو کنید.", 409)
        _write(conn, {**values, "challenge_id": token, "challenge_status": "scheduled", "challenge_settlement_id": ""})
    return token


def cancel() -> None:
    with db.tx() as conn:
        _write(conn, {"challenge_status": "cancelled", "challenge_announce_pending": "0"})


def transition(token: str, expected: str, target: str) -> bool:
    with db.tx() as conn:
        state = dict(conn.execute("SELECT key,value FROM settings WHERE key LIKE 'challenge_%'").fetchall())
        if not token or run_id(state) != token or state.get("challenge_status") != expected:
            return False
        _write(conn, {"challenge_status": target})
        return True


def claim_announcement(token: str) -> bool:
    with db.tx() as conn:
        state = dict(conn.execute("SELECT key,value FROM settings WHERE key LIKE 'challenge_%'").fetchall())
        if (not token or run_id(state) != token or state.get("challenge_status") != "scheduled"
                or state.get("challenge_announce_pending") != "1"):
            return False
        _write(conn, {"challenge_announce_pending": "0"})
        return True


def claim_settlement(token: str) -> bool:
    """Only one tick may settle a run; keep it cancellable during result delivery."""
    with db.tx() as conn:
        state = dict(conn.execute("SELECT key,value FROM settings WHERE key LIKE 'challenge_%'").fetchall())
        if (not token or run_id(state) != token or state.get("challenge_status") != "active"
                or state.get("challenge_settlement_id") == token):
            return False
        _write(conn, {"challenge_settlement_id": token})
        return True


def is_current(token: str, statuses=("scheduled", "active")) -> bool:
    state = snapshot()
    return bool(token) and run_id(state) == token and state.get("challenge_status") in statuses
