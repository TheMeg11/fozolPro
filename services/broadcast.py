"""Audience selection and restart-safe delivery receipts for the chat admin panel.

The mini-app and bot share SQLite, but not jobs. Bot receipts use their own
job ID namespace and are removed on completion or explicit cancellation.
"""
from __future__ import annotations

import json
import secrets
from datetime import timedelta

import jdatetime

from services import db
from services.common import TEHRAN, iso, now

TARGETS = {
    "all": "همه",
    "vip": "VIP",
    "free": "غیر VIP",
    "week": "کاربران تازه این هفته",
    "today": "کاربران جدید امروز",
    "month": "کاربران جدید این ماه",
}
STATE_KEY = "broadcast_resume_state"
_ELIGIBLE = ("COALESCE(u.blocked,0)=0 AND COALESCE(u.blocked_bot,0)=0 "
             "AND COALESCE(u.blocked_by_admin,0)=0 AND COALESCE(u.is_banned,0)=0")


def _audience(target: str, at) -> tuple[str, tuple]:
    """One predicate for both the preview count and the confirmed queue."""
    local = at.astimezone(TEHRAN)
    today = local.date()
    sql = f"FROM users u WHERE {_ELIGIBLE}"
    if target == "all":
        return sql, ()
    if target in ("vip", "free"):
        # The legacy date includes its last day; the mini-app stores an ISO instant.
        sql += (" AND (CASE WHEN julianday(u.vip_until)>julianday(?) OR EXISTS "
                "(SELECT 1 FROM vip v WHERE v.user_id=u.user_id AND date(v.expire_date)>=?) "
                "THEN 1 ELSE 0 END)=?")
        return sql, (iso(at), today.isoformat(), int(target == "vip"))
    if target == "today":
        start = today
    elif target == "week":
        start = today - timedelta(days=(today.weekday() + 2) % 7)  # Saturday
    elif target == "month":
        start = today - timedelta(days=jdatetime.date.fromgregorian(date=today).day - 1)
    else:
        raise ValueError("Unknown broadcast audience")
    # Bot created_at is Tehran wall time. Mini-app-only users have UTC joined_at.
    sql += (" AND COALESCE(datetime(u.created_at), datetime(u.joined_at,'+210 minutes')) "
            "BETWEEN ? AND ?")
    return sql, (start.isoformat(), local.strftime("%Y-%m-%d %H:%M:%S"))


def count(target: str) -> int:
    sql, args = _audience(target, now())
    return db.scalar("SELECT COUNT(*) " + sql, args)


def _saved() -> dict | None:
    raw = db.scalar("SELECT value FROM settings WHERE key=?", (STATE_KEY,), "")
    if not raw:
        return None
    try:
        state = json.loads(raw)
    except (ValueError, TypeError):
        return None  # a damaged checkpoint must not disable the panel
    if not isinstance(state, dict) or state.get("active") != 1:
        return None
    if not all(isinstance(state.get(k), int) and state[k] >= 0
               for k in ("total", "done", "sent", "failed", "blocked")):
        return None
    if "job_id" not in state:
        # Only pre-audience checkpoints lack both fields. Never widen a new job.
        if "target" in state:
            return None
        state["target"] = "all"
    elif not str(state["job_id"]).startswith("bot-") or not isinstance(state.get("target"), str):
        return None  # never read or delete a mini-app queue
    return state


def interrupted() -> dict | None:
    state = _saved()
    if not state or "job_id" not in state:
        return state
    counts = {r["status"]: r["n"] for r in db.rows(
        "SELECT status, COUNT(*) n FROM broadcast_targets WHERE job_id=? GROUP BY status",
        (state["job_id"],))}
    for status, key in (("ok", "sent"), ("blocked", "blocked"), ("failed", "failed")):
        state[key] += counts.get(status, 0)
    state["done"] = state["total"] - counts.get("pending", 0)
    return state


def begin(state: dict, *, legacy=False) -> dict:
    """Freeze recipients and source atomically. OFFSET is only for pre-upgrade jobs."""
    at = now()
    sql, args = _audience(state["target"], at)
    job = {"sent": 0, "blocked": 0, "failed": 0, "done": 0, **state,
           "active": 1, "job_id": "bot-" + secrets.token_hex(12)}
    with db.tx() as c:
        active = _saved()
        if active and not (legacy and active == state and "job_id" not in active):
            raise RuntimeError("Another bot broadcast is pending")
        result = c.execute(
            "INSERT INTO broadcast_targets(job_id,user_id,status,updated_at) "
            "SELECT ?,u.user_id,'pending',? " + sql + " ORDER BY u.user_id LIMIT -1 OFFSET ?",
            (job["job_id"], iso(at), *args, job["done"]))
        job["total"] = job["done"] + result.rowcount
        c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (STATE_KEY, json.dumps(job)))
    return job


def pending(job_id: str, page_size: int):
    """Keyset pages, never an open SQLite cursor across a network call."""
    last = -(2**63)  # keep the (job_id, user_id) index range usable on every page
    while True:
        page = db.rows(
            f"SELECT t.user_id, (u.user_id IS NOT NULL AND {_ELIGIBLE}) AS eligible "
            "FROM broadcast_targets t LEFT JOIN users u ON u.user_id=t.user_id "
            "WHERE t.job_id=? AND t.status='pending' AND t.user_id>? "
            "ORDER BY t.user_id LIMIT ?", (job_id, last, page_size))
        for row in page:
            last = row["user_id"]
            yield last, bool(row["eligible"])
        if len(page) < page_size:
            return


def record(job_id: str, uid: int, result: str) -> None:
    with db.tx() as c:
        c.execute("UPDATE broadcast_targets SET status=?, updated_at=? WHERE job_id=? AND user_id=?",
                  (result, iso(), job_id, uid))
        if result == "blocked":
            c.execute("UPDATE users SET blocked_bot=1 WHERE user_id=?", (uid,))


def clear(job_id: str | None, *, stats: str | None = None) -> None:
    with db.tx() as c:
        state = _saved()
        if state and state.get("job_id") == job_id:
            c.execute("DELETE FROM settings WHERE key=?", (STATE_KEY,))
            if job_id:
                c.execute("DELETE FROM broadcast_targets WHERE job_id=?", (job_id,))
            if stats:
                c.executemany("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", [
                    ("last_broadcast_stats", stats), ("last_broadcast_at", str(int(now().timestamp())))])
