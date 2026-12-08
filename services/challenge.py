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
    token=uuid.uuid4().hex
    import json
    try: cfg=json.loads(values.get("challenge_config_json","{}"))
    except (ValueError,TypeError): cfg={}
    cfg.setdefault("start_utc",values.get("challenge_start_utc")); cfg.setdefault("end_utc",values.get("challenge_end_utc"))
    from services import challenge_ops
    challenge_ops.ensure_schema()
    with db.tx() as conn:
        row=conn.execute("SELECT value FROM settings WHERE key='challenge_status'").fetchone()
        if row and row[0] in ("scheduled","active","paused"):
            raise AppError("BUSY","یک چالش در جریان است؛ اول آن را لغو کنید.",409)
        _write(conn,{**values,"challenge_id":token,"challenge_status":"scheduled","challenge_settlement_id":"",
                     "challenge_announce_claimed_at":"","challenge_announce_claim_id":""})
        conn.execute("INSERT INTO challenge_runs(challenge_id,status,config_json,created_at,result_json) VALUES(?,?,?,?, '{}')",
                     (token,"scheduled",json.dumps(cfg,ensure_ascii=False),datetime.now(timezone.utc).isoformat()))
    return token


def cancel() -> None:
    token = run_id(snapshot())
    with db.tx() as conn:
        _write(conn, {"challenge_status": "cancelled", "challenge_announce_pending": "0",
                      "challenge_announce_claimed_at":"","challenge_announce_claim_id":""})
    if token:
        try:
            from services import challenge_ops
            challenge_ops.status_changed(token, "cancelled")
        except Exception:
            pass


def cancel_if_below_minimum(token: str, minimum: int) -> dict | None:
    """Atomically compare confirmed entries at start and cancel if the threshold is missed.

    Payment confirmation and this check serialize through SQLite's write lock, so a
    successful payment cannot slip between counting entries and closing the run.
    """
    minimum=int(minimum or 0)
    if minimum<=0: return None
    from services import challenge_ops
    challenge_ops.ensure_schema()
    with db.tx() as conn:
        state=dict(conn.execute("SELECT key,value FROM settings WHERE key LIKE 'challenge_%'").fetchall())
        if run_id(state)!=token or state.get("challenge_status")!="scheduled": return None
        count=int(conn.execute("SELECT COUNT(*) FROM challenge_entries WHERE challenge_id=? AND status='joined' AND excluded=0",(token,)).fetchone()[0] or 0)
        if count>=minimum: return None
        _write(conn,{"challenge_status":"cancelled","challenge_announce_pending":"0",
                     "challenge_announce_claimed_at":"","challenge_announce_claim_id":""})
    challenge_ops.status_changed(token,"cancelled")
    return {"challenge_id":token,"minimum":minimum,"participants":count}


def transition(token: str, expected: str, target: str) -> bool:
    with db.tx() as conn:
        state = dict(conn.execute("SELECT key,value FROM settings WHERE key LIKE 'challenge_%'").fetchall())
        if not token or run_id(state) != token or state.get("challenge_status") != expected:
            return False
        updates={"challenge_status":target}
        if target in ("cancelled","finished"):
            updates.update({"challenge_announce_pending":"0","challenge_announce_claimed_at":"","challenge_announce_claim_id":""})
        _write(conn, updates)
    try:
        from services import challenge_ops
        challenge_ops.status_changed(token, target)
    except Exception:
        pass
    return True


def claim_announcement(token: str, lease_seconds: int = 120, claim_id: str | None = None) -> bool:
    """Claim one announcement worker; ownership is renewed while delivery is running."""
    now_utc=datetime.now(timezone.utc)
    claim_id=claim_id or uuid.uuid4().hex
    with db.tx() as conn:
        state=dict(conn.execute("SELECT key,value FROM settings WHERE key LIKE 'challenge_%'").fetchall())
        if not token or run_id(state)!=token or state.get("challenge_status") not in ("scheduled","active") or state.get("challenge_announce_pending")!="1":
            return False
        try:
            claimed=datetime.fromisoformat(state.get("challenge_announce_claimed_at",""))
            if claimed.tzinfo is None: claimed=claimed.replace(tzinfo=timezone.utc)
            if (now_utc-claimed).total_seconds()<max(15,int(lease_seconds)): return False
        except (ValueError,TypeError): pass
        _write(conn,{"challenge_announce_claimed_at":now_utc.isoformat(),"challenge_announce_claim_id":claim_id})
        return True


def renew_announcement(token: str, claim_id: str, lease_seconds: int = 120) -> bool:
    """Keep a long broadcast leased; a restarted process can recover after the lease expires."""
    now_utc=datetime.now(timezone.utc)
    with db.tx() as conn:
        state=dict(conn.execute("SELECT key,value FROM settings WHERE key LIKE 'challenge_%'").fetchall())
        if (not token or run_id(state)!=token or state.get("challenge_status") not in ("scheduled","active")
                or state.get("challenge_announce_pending")!="1" or state.get("challenge_announce_claim_id")!=claim_id):
            return False
        _write(conn,{"challenge_announce_claimed_at":now_utc.isoformat()})
        return True


def complete_announcement(token: str, claim_id: str | None = None) -> bool:
    with db.tx() as conn:
        state=dict(conn.execute("SELECT key,value FROM settings WHERE key LIKE 'challenge_%'").fetchall())
        if (not token or run_id(state)!=token or state.get("challenge_status") not in ("scheduled","active")
                or (claim_id is not None and state.get("challenge_announce_claim_id")!=claim_id)):
            return False
        _write(conn,{"challenge_announce_pending":"0","challenge_announce_claimed_at":"","challenge_announce_claim_id":""})
        return True


def claim_settlement(token: str, lease_seconds: int = 120) -> bool:
    """Claim settlement with an expiring lease so a crashed worker can recover.

    Side effects are independently idempotent in challenge_ops; the lease prevents
    concurrent workers but does not permanently lock a run after process restart.
    """
    now_utc = datetime.now(timezone.utc)
    with db.tx() as conn:
        state = dict(conn.execute("SELECT key,value FROM settings WHERE key LIKE 'challenge_%'").fetchall())
        if not token or run_id(state) != token or state.get("challenge_status") != "active":
            return False
        if state.get("challenge_settlement_id") == token:
            try:
                stamp = datetime.fromisoformat(state.get("challenge_settlement_at", ""))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                if (now_utc - stamp).total_seconds() < max(15, int(lease_seconds)):
                    return False
            except (ValueError, TypeError):
                pass
        _write(conn, {"challenge_settlement_id": token, "challenge_settlement_at": now_utc.isoformat()})
        return True


def is_current(token: str, statuses=("scheduled", "active")) -> bool:
    state = snapshot()
    return bool(token) and run_id(state) == token and state.get("challenge_status") in statuses
