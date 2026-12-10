"""پنل سوپر ادمین: آمار، کاربران، پخش همگانی، بکاپ. مجوز در لایهٔ API/ربات با settings.is_admin چک می‌شود."""
from __future__ import annotations

import logging
import json
import os
import secrets
import sqlite3
import tempfile
import threading
import time
from datetime import timedelta

import bot_sender
import settings
from services import avatars, bale_api, bot_settings, challenge, challenge_ops, db, legacy_bridge, snoop, support, users, vip
from services.common import AppError, TEHRAN, display_name, iso, jalali, now, tehran_day_start

log = logging.getLogger("admin")
_bc_lock = threading.Lock()
_bc_job_locks: dict[str, threading.Lock] = {}


# v6.0: یک worker برای هر job؛ اجرای هم‌زمان/resume همان job نمی‌تواند دو ارسال انجام دهد.
def _run_broadcast(job_id: str, ids: list[int] | None, send) -> None:
    with _bc_lock:
        job_lock = _bc_job_locks.setdefault(job_id, threading.Lock())
    with job_lock:
        _run_broadcast_once(job_id, ids, send)


def stats() -> dict:
    """آمار پنل ادمین مینی‌اپ.

    v5.4: اعداد اصلی از services.dashboard می‌آیند (همان داشبورد ربات — تقویم تهران، درآمد ربات +
    مینی‌اپ، فعال ماندگار) و کل داده‌های داشبورد در کلید `dashboard` برگردانده می‌شود.
    users.created_at به وقت محلی تهران نوشته می‌شود (TZ کانتینر)؛ بقیهٔ ستون‌ها UTC هستند."""
    from services import dashboard

    d = dashboard.collect()
    tr = {t["key"]: t for t in d["trends"]}
    u, v, tp, sy = d.get("users") or {}, d.get("vip") or {}, d.get("traps") or {}, d.get("system") or {}
    utc_fmt = "%Y-%m-%d %H:%M:%S"
    chart = []
    for k in range(13, -1, -1):
        s, e = tehran_day_start(k), tehran_day_start(k) + timedelta(days=1)
        s_loc, e_loc = s.astimezone(TEHRAN).strftime(utc_fmt), e.astimezone(TEHRAN).strftime(utc_fmt)
        s_utc, e_utc = s.strftime(utc_fmt), e.strftime(utc_fmt)
        chart.append({"date": iso(s),
                      "new_users": db.scalar("SELECT COUNT(*) FROM users WHERE created_at>=? AND created_at<?", (s_loc, e_loc), 0),
                      "snoops": db.scalar("SELECT COUNT(*) FROM clicks WHERE clicked_at>=? AND clicked_at<?", (s_utc, e_utc), 0),
                      "anon": db.scalar("SELECT COUNT(*) FROM anon_logs WHERE datetime(timestamp)>=? AND datetime(timestamp)<?",
                                        (s_utc, e_utc), 0),
                      "day_local": s.astimezone(TEHRAN).date().isoformat()})
    week_loc = tehran_day_start(6).astimezone(TEHRAN).strftime(utc_fmt)
    month_loc = tehran_day_start(29).astimezone(TEHRAN).strftime(utc_fmt)
    return {
        "users_total": u.get("total", 0),
        "users_today": tr["new_users"]["today"],
        "users_active_today": tr["active"]["today"],
        "users_week": db.scalar("SELECT COUNT(*) FROM users WHERE created_at>=?", (week_loc,)),
        "vip_active": v.get("active", 0),
        "revenue_month": v.get("revenue_30d", 0),
        "snoops_today": tr["clicks"]["today"],
        "anon_today": tr["anon"]["today"],
        "open_tickets": sy.get("open_tickets", support.open_count()),
        "banned": u.get("banned", 0),
        "chart": chart,
        "users_month": db.scalar("SELECT COUNT(*) FROM users WHERE created_at>=?", (month_loc,)),
        "users_week_active": u.get("wau", 0),
        "vip_expiring_7d": v.get("expiring_7d", 0),
        "vip_revenue_total": v.get("revenue_total", 0),
        "vip_ever": v.get("buyers", 0),
        "traps_total": tp.get("traps_total", 0),
        "anon_total": tp.get("anon_30d", 0),
        "spins_total": tp.get("spins_total", 0),
        "challenge_status": challenge_view(),
        "dashboard": d,
    }


def search_users(q: str = "", flt: str = "all", sort: str = "recent", limit: int = 50) -> dict:
    where, params = ["1=1"], []
    q = (q or "").strip().lstrip("@")
    if q:
        if q.isdigit():
            where.append("(CAST(users.user_id AS TEXT) LIKE ?)")  # users. — چون JOIN vip هم user_id دارد
            params.append(f"{q}%")
        else:
            where.append("(first_name LIKE ? OR last_name LIKE ? OR username LIKE ? OR (first_name || ' ' || COALESCE(last_name,'')) LIKE ?)")
            params += [f"%{q}%"] * 4
    if flt == "vip":
        where.append("(users.vip_until > ? OR v.expire_date >= ?)")
        params.append(iso())
        params.append(legacy_bridge.today_tehran().isoformat())
    elif flt == "banned":
        where.append("(COALESCE(users.is_banned,0)=1 OR COALESCE(users.blocked_by_admin,0)=1)")
    w = " AND ".join(where)
    total = db.scalar(f"SELECT COUNT(*) FROM users LEFT JOIN vip v ON v.user_id=users.user_id WHERE {w}", params)
    # v4.3: مرتب‌سازی بر اساس معیارهای مختلف (پنل ادمین مینی‌اپ)
    ts = iso()
    tday = legacy_bridge.today_tehran().isoformat()
    vip_expr = f"(CASE WHEN (users.vip_until > '{ts}' OR v.expire_date >= '{tday}') THEN 1 ELSE 0 END)"
    order = {
        "recent": "COALESCE(users.last_seen, users.created_at) DESC",
        "joined": "COALESCE(users.joined_at, users.created_at) DESC",
        "level":  "COALESCE(users.xp, 0) DESC",
        "vip":    f"{vip_expr} DESC, COALESCE(users.vip_until, '') DESC",
        "name":   "(first_name || ' ' || COALESCE(last_name,'')) COLLATE NOCASE ASC",
        "snoops": "(SELECT COUNT(*) FROM clicks c WHERE c.owner_id=users.user_id) DESC, COALESCE(users.last_seen, users.created_at) DESC",
        "traps":  "(SELECT COUNT(*) FROM traps t WHERE t.owner_id=users.user_id) DESC, COALESCE(users.last_seen, users.created_at) DESC",
    }.get(sort, "COALESCE(users.last_seen, users.created_at) DESC")
    rs = db.rows(f"""SELECT users.*, v.expire_date AS bot_vip_date FROM users
                     LEFT JOIN vip v ON v.user_id=users.user_id WHERE {w}
                     ORDER BY {order} LIMIT ?""", params + [limit])
    return {"total": total, "sort": sort, "items": [{"id": r["user_id"], "name": display_name(r), "username": r.get("username"), "is_vip": _row_is_vip(r), "avatar": avatars.url_for(r["user_id"]),
                                       "banned": bool(r.get("is_banned") or r.get("blocked_by_admin")), "level": users.level_info(r.get("xp") or 0)["level"], "xp": r.get("xp") or 0, "joined_at": r.get("joined_at") or r.get("created_at")} for r in rs]}


def _row_is_vip(r: dict) -> bool:
    if vip.until_active(r.get("vip_until")):
        return True
    bd = r.get("bot_vip_date")
    return bool(bd and str(bd) >= legacy_bridge.today_tehran().isoformat())


def user_detail(user_id: int) -> dict:
    u = users.get(user_id)
    return {
        "user": {"id": u["user_id"], "name": display_name(u), "username": u.get("username"), "joined_at": u.get("joined_at"), "last_seen": u.get("last_seen"), "avatar": avatars.url_for(user_id)},
        "banned": bool(u.get("is_banned")), "vip": vip.status(user_id), "xp": users.level_info(u.get("xp") or 0),
        # v4.7: تعداد اخطارها — همان پروندهٔ کاربر پنل شیشه‌ای
        "warnings": int(db.scalar("SELECT COALESCE(warning_count,0) FROM users WHERE user_id=?", (user_id,), 0)),
        "stats": {"snoops": db.scalar("SELECT COUNT(DISTINCT clicker_id) FROM clicks WHERE owner_id=?", (user_id,)),
                  "traps": db.scalar("SELECT COUNT(*) FROM traps WHERE owner_id=?", (user_id,)),
                  "spins": db.scalar("SELECT COUNT(*) FROM wheel_spins WHERE user_id=?", (user_id,))},
        "payments": vip.payments_of(user_id),
    }


def change_vip(user_id: int, action: str, days: int = 0) -> dict:
    users.get(user_id)
    if action == "add":
        st = vip.extend(user_id, days)
        note = f"🎁 {days} روز به اشتراک VIP شما اضافه شد.\nانقضا: {jalali(st['expires_at'])}"
    elif action == "reduce":
        st = vip.reduce(user_id, days)
        note = f"ℹ️ اشتراک VIP شما {days} روز کاهش یافت." + (f"\nانقضا: {jalali(st['expires_at'])}" if st["active"] else "")
    elif action == "cancel":
        vip.cancel(user_id)
        note = "ℹ️ اشتراک VIP شما توسط مدیریت لغو شد."
    else:
        raise AppError("VALIDATION_ERROR", "عملیات نامعتبر است.", 422)
    try:
        bale_api.send_message(user_id, note)
    except AppError:
        pass
    return user_detail(user_id)


def set_ban(admin_id: int, user_id: int, banned: bool) -> dict:
    if user_id == admin_id:
        raise AppError("VALIDATION_ERROR", "نمی‌توانید خودتان را مسدود کنید.", 422)
    users.set_banned(user_id, banned)
    return user_detail(user_id)


def direct_message(user_id: int, text: str) -> dict:
    text = (text or "").strip()
    if not text:
        raise AppError("VALIDATION_ERROR", "متن پیام خالی است.", 422)
    users.get(user_id)
    bale_api.send_message(user_id, text)
    return {"sent": True}


# ---------------- v4.7: اخطار به کاربر (هم‌ارز دکمهٔ پنل شیشه‌ای) ----------------
WARN_BAN_THRESHOLD = 3  # مثل ربات: اخطار سوم = مسدودیت خودکار


def warn_user(user_id: int, reason: str = "اخطار از طرف مدیر") -> dict:
    """افزایش شمارندهٔ اخطار + پیام به کاربر + مسدودیت خودکار در اخطار سوم.
    همان جریان admin_review_ ربات (increment_warning → WARNING_MESSAGE/BAN_MESSAGE)."""
    users.get(user_id)
    reason = (reason or "").strip() or "اخطار از طرف مدیر"
    with db.tx() as c:
        c.execute("UPDATE users SET warning_count = COALESCE(warning_count, 0) + 1 WHERE user_id=?", (user_id,))
        current = int(c.execute("SELECT COALESCE(warning_count,0) FROM users WHERE user_id=?",
                                (user_id,)).fetchone()[0] or 0)
    if current >= WARN_BAN_THRESHOLD:
        users.set_banned(user_id, True)
        try:
            bale_api.send_message(user_id,
                                  "⛔ *اخطار ۳ از ۳ – حساب شما مسدود شد*\n\n"
                                  "به دلیل دریافت سه اخطار پیاپی، دسترسی شما به تمام قابلیت‌های ربات برای همیشه مسدود گردید.\n\n"
                                  "🪦 *مدیریت فضول‌یاب*", parse_mode="Markdown")
        except AppError:
            pass
        return {**user_detail(user_id), "warn": {"count": current, "banned": True}}
    try:
        bale_api.send_message(user_id,
                              f"⚠️ *اخطار {current} از 3 از طرف مدیر ربات فضول‌یاب*\n\n"
                              f"گزارشی مبنی بر *{bale_api.escape_md(reason)}* از سمت شما دریافت شده است.\n"
                              "طبق قوانین ربات، این نوع رفتار قابل قبول نیست.\n\n"
                              "❌ در صورت تکرار، دسترسی شما به تمام قابلیت‌های ربات *برای همیشه مسدود* خواهد شد.\n\n"
                              "👮 لطفاً قوانین رو رعایت کن.\n"
                              "🕷️ *مدیریت فضول‌یاب*", parse_mode="Markdown")
    except AppError:
        pass
    return {**user_detail(user_id), "warn": {"count": current, "banned": False}}


def reset_warnings(user_id: int) -> dict:
    """بازنشانی اخطارها (همان دکمهٔ ربات) + رفع مسدودیت ناشی از اخطار."""
    users.get(user_id)
    with db.tx() as c:
        c.execute("UPDATE users SET warning_count = 0 WHERE user_id=?", (user_id,))
    return user_detail(user_id)


# ---------------- پخش همگانی ----------------
def _targets(target: str) -> list[int]:
    ts = iso()
    # v5.3: کاربرانی که ربات را بلاک کرده‌اند (blocked_bot=1) کنار گذاشته می‌شوند — ارسال بی‌فایده نیست
    sql = {"all": "SELECT user_id FROM users WHERE COALESCE(is_banned,0)=0 AND COALESCE(blocked_by_admin,0)=0 AND COALESCE(blocked_bot,0)=0",
           "vip": ("SELECT u.user_id FROM users u LEFT JOIN vip v ON v.user_id=u.user_id "
                   "WHERE COALESCE(u.is_banned,0)=0 AND COALESCE(u.blocked_by_admin,0)=0 AND COALESCE(u.blocked_bot,0)=0 AND "
                   "(u.vip_until>? OR v.expire_date>=?)"),
           "free": ("SELECT u.user_id FROM users u LEFT JOIN vip v ON v.user_id=u.user_id "
                    "WHERE COALESCE(u.is_banned,0)=0 AND COALESCE(u.blocked_by_admin,0)=0 AND COALESCE(u.blocked_bot,0)=0 AND "
                    "(u.vip_until IS NULL OR u.vip_until<=?) AND (v.expire_date IS NULL OR v.expire_date<?)")}.get(target)
    if not sql:
        raise AppError("VALIDATION_ERROR", "گروه مخاطبان نامعتبر است.", 422)
    if target == "all":
        return [r["user_id"] for r in db.rows(sql)]
    tday = legacy_bridge.today_tehran().isoformat()
    return [r["user_id"] for r in db.rows(sql, (ts, tday) if target == "vip" else (ts, tday))]


def broadcast_meta() -> dict:
    ts = iso()
    allc = db.scalar("SELECT COUNT(*) FROM users WHERE COALESCE(is_banned,0)=0 AND COALESCE(blocked_by_admin,0)=0")
    vipc = db.scalar(
        "SELECT COUNT(*) FROM users u LEFT JOIN vip v ON v.user_id=u.user_id "
        "WHERE COALESCE(u.is_banned,0)=0 AND COALESCE(u.blocked_by_admin,0)=0 AND "
        "(u.vip_until>? OR v.expire_date>=?)", (ts, legacy_bridge.today_tehran().isoformat()))
    jobs = db.rows("SELECT * FROM broadcast_jobs ORDER BY created_at DESC LIMIT 5")
    return {"counts": {"all": allc, "vip": vipc, "free": allc - vipc}, "jobs": [_job_view(j) for j in jobs],
            "speed": broadcast_speed()}


def _job_view(j: dict) -> dict:
    return {"id": j["id"], "target": j["target"], "text_preview": j["text"][:80], "status": j["status"], "total": j["total"], "sent": j["sent"], "failed": j["failed"], "created_at": j["created_at"]}


# v6.0: ذخیرهٔ queue کامل در همان تراکنش ساخت job، برای resume بدون ارسال مجدد.
def start_broadcast(text: str, target: str, sender=None) -> dict:
    text = (text or "").strip()
    if len(text) < 3:
        raise AppError("VALIDATION_ERROR", "متن پیام خیلی کوتاه است.", 422)
    with _bc_lock:
        if db.scalar("SELECT COUNT(*) FROM broadcast_jobs WHERE status='running'"):
            raise AppError("BUSY", "یک پخش همگانی در حال اجراست؛ صبر کنید تا تمام شود.", 409)
        ids = _targets(target)
        job_id = f"b-{int(time.time())}-{secrets.token_hex(2)}"
        created = iso()
        with db.tx() as c:
            c.execute("INSERT INTO broadcast_jobs(id, target, text, status, total, created_at) VALUES(?,?,?, 'running', ?, ?)",
                      (job_id, target, text, len(ids), created))
            c.executemany(
                "INSERT INTO broadcast_targets(job_id,user_id,status,updated_at) VALUES(?,?,'pending',?)",
                [(job_id, uid, created) for uid in ids],
            )
    # v6.0: lane پخش؛ ارسال واقعی فقط در اجرای دستی job انجام می‌شود.
    send = sender or (lambda uid: bale_api.send_message(uid, text, level=bot_sender.BULK))
    threading.Thread(target=_run_broadcast, args=(job_id, ids, send), name=f"broadcast-{job_id}", daemon=True).start()
    return {"job_id": job_id, "total": len(ids)}


def _run_broadcast_once(job_id: str, ids: list[int] | None, send) -> None:
    """v6.0: سه دور تحویل ترتیبی با رسید یکتا برای هر گیرنده و طبقه‌بندی خطا."""
    started_at = time.monotonic()
    executed_rounds = 0
    stable_rates: list[float] = []
    job = db.row("SELECT text FROM broadcast_jobs WHERE id=?", (job_id,))
    payload_text = job["text"] if job else ""

    def save(uid: int, status: str, error: str | None = None, increment: int = 1) -> None:
        db.execute(
            "UPDATE broadcast_targets SET status=?, attempts=COALESCE(attempts,0)+?, last_error=?, updated_at=? "
            "WHERE job_id=? AND user_id=?",
            (status, increment, error, iso(), job_id, uid),
        )

    def progress() -> None:
        counts = {r["status"]: r["n"] for r in db.rows(
            "SELECT status,COUNT(*) AS n FROM broadcast_targets WHERE job_id=? GROUP BY status", (job_id,))}
        ok = counts.get("ok", 0)
        failed = max(0, sum(counts.values()) - ok)
        db.execute("UPDATE broadcast_jobs SET sent=?,failed=? WHERE id=?", (ok, failed, job_id))

    try:
        for round_no in range(1, 4):
            queue = [r["user_id"] for r in db.rows(
                "SELECT user_id FROM broadcast_targets WHERE job_id=? AND status IN ('pending','failed_network') ORDER BY user_id",
                (job_id,))]
            if not queue:
                break  # R7: دور خالی اجرا نمی‌شود.
            if round_no > 1:
                bot_sender.pause_all(bot_sender.ROUND_PAUSE)
                time.sleep(bot_sender.ROUND_PAUSE)
                next_rate = min(2.0 * bot_sender.stable_bulk_rate(), bot_sender.MAX_BULK_RATE)
                bot_sender.set_bulk_rate(next_rate)
            executed_rounds += 1
            for index, uid in enumerate(queue, 1):
                try:
                    send(uid)
                    save(uid, "ok")
                except Exception as exc:
                    code = getattr(exc, "code", "")
                    details = getattr(exc, "details", {}) or {}
                    description = str(details.get("description", ""))
                    if code == "BOT_BLOCKED":
                        save(uid, "blocked", description or str(exc))
                    elif code == "BALE_RATE_LIMITED":
                        # gated() همین پیام را داخل بودجهٔ ۹۰۰s retry می‌کند؛ شکست نهایی در دور بعد retry می‌شود.
                        save(uid, "pending", description or str(exc))
                    elif code == "BALE_UNAVAILABLE":
                        last_error = str(exc)
                        retry_attempts = 0
                        for delay in (2, 4, 8):
                            time.sleep(delay)
                            retry_attempts += 1
                            try:
                                send(uid)
                                save(uid, "ok", increment=1 + retry_attempts)
                                last_error = ""
                                break
                            except Exception as retry_exc:
                                last_error = str(retry_exc)
                                retry_code = getattr(retry_exc, "code", "")
                                retry_details = getattr(retry_exc, "details", {}) or {}
                                retry_desc = str(retry_details.get("description", ""))
                                if retry_code == "BOT_BLOCKED":
                                    save(uid, "blocked", retry_desc or str(retry_exc), increment=1 + retry_attempts)
                                    last_error = ""
                                    break
                                if retry_code == "BALE_API_ERROR" and "BUTTON_TYPE_INVALID" in retry_desc:
                                    log.error("broadcast %s BUTTON_TYPE_INVALID user=%s payload=%r", job_id, uid,
                                              {"chat_id": uid, "text": payload_text})
                                    save(uid, "failed_payload", retry_desc, increment=1 + retry_attempts)
                                    last_error = ""
                                    break
                                if retry_code != "BALE_UNAVAILABLE":
                                    # 429 را برای دور بعد نگه‌دار؛ خطای قطعی/نامشخص را هم بی‌دلیل retry نکن.
                                    save(uid, "pending" if retry_code == "BALE_RATE_LIMITED" else "failed_network",
                                         retry_desc or last_error, increment=1 + retry_attempts)
                                    last_error = ""
                                    break
                        if last_error:
                            save(uid, "failed_network", last_error, increment=4)
                    elif code == "BALE_API_ERROR" and "BUTTON_TYPE_INVALID" in description:
                        log.error("broadcast %s BUTTON_TYPE_INVALID user=%s payload=%r", job_id, uid,
                                  {"chat_id": uid, "text": payload_text})
                        save(uid, "failed_payload", description)
                    else:
                        log.exception("broadcast %s send failed for user %s", job_id, uid)
                        save(uid, "failed_network", str(exc))
                if index % 25 == 0:
                    progress()
            progress()  # وضعیت به‌روز در پایان هر دور
            stable_rates.append(bot_sender.stable_bulk_rate())

        # v6.0: پس از دور سوم هیچ گیرندهٔ باقیمانده‌ای در صف retry باقی نمی‌ماند.
        db.execute(
            "UPDATE broadcast_targets SET status='failed_undelivered', updated_at=? "
            "WHERE job_id=? AND status IN ('pending','failed_network')",
            (iso(), job_id),
        )
    except Exception:
        log.exception("broadcast %s crashed", job_id)
    finally:
        progress()
        finished_at = time.monotonic()
        elapsed = max(0.0, finished_at - started_at)
        db.execute("UPDATE broadcast_jobs SET status='done',finished_at=? WHERE id=?", (iso(), job_id))
        counts = {r["status"]: r["n"] for r in db.rows(
            "SELECT status,COUNT(*) AS n FROM broadcast_targets WHERE job_id=? GROUP BY status", (job_id,))}
        failed_users = [r["user_id"] for r in db.rows(
            "SELECT user_id FROM broadcast_targets WHERE job_id=? AND status='failed_undelivered' ORDER BY user_id",
            (job_id,))]
        log.info("broadcast %s done statuses=%s rounds=%d elapsed=%.1fs", job_id, counts, executed_rounds, elapsed)
        if settings.ADMIN_ID:
            report = (
                f"📋 گزارش پخش همگانی\nشناسه: {job_id}\nگیرنده‌ها: {sum(counts.values())}\n"
                f"✅ موفق: {counts.get('ok', 0)}\n🚫 مسدود: {counts.get('blocked', 0)}\n"
                f"🌐 خطای شبکه: {counts.get('failed_network', 0)}\n"
                f"🧩 payload نامعتبر: {counts.get('failed_payload', 0)}\n"
                f"⚠️ تحویل‌نشده: {counts.get('failed_undelivered', 0)}\n"
                f"🔁 دورهای اجراشده: {executed_rounds}\n⏱ زمان کل: {elapsed:.1f} ثانیه\n"
                f"📈 نرخ پایدار هر دور: {', '.join(f'{r:.2f}' for r in stable_rates) or '—'}"
            )
            if failed_users:
                if len(failed_users) <= 50:
                    report += "\nکاربران تحویل‌نشده: " + ", ".join(map(str, failed_users))
                else:
                    report += f"\nکاربران تحویل‌نشده: {len(failed_users)} نفر"
            try:
                bale_api.send_message(settings.ADMIN_ID, report, level=bot_sender.NORMAL)
            except Exception:
                log.exception("could not send broadcast completion report to superadmin for %s", job_id)


# ---------------- v6.0: سرعت ارسال قابل تنظیم از پنل ادمین ----------------
# مقادیر در جدول settings ذخیره می‌شوند و در استارت‌آپ بازسازی می‌شوند؛ تغییر از
# پنل لحظتی (زیر قفل گیت) اعمال می‌شود؛ نرخ تعاملی ۲.۸ مستقل از سقف bulk برابر ۱۲ است.
_SPEED_KEY_GATE = "broadcast_gate_rate"
_SPEED_KEY_BULK = "broadcast_bulk_rate"


def broadcast_speed() -> dict:
    """وضعیت نرخ‌های ارسال فعلی + مقادیر ذخیره‌شده."""
    import bot_sender

    g = _spd_float(db.kv_get(_SPEED_KEY_GATE), bot_sender.RATE_PER_SEC)
    b = _spd_float(db.kv_get(_SPEED_KEY_BULK), bot_sender.BULK_RATE_PER_SEC)
    return {
        "gate_rate_per_sec": round(g, 2),
        "bulk_rate_per_sec": round(b, 2),
        "max_gate_rate": bot_sender.MAX_GATE_RATE,
        "max_bulk_rate": bot_sender.MAX_BULK_RATE,
        "applied": bot_sender.sender_speed(),
    }


def _spd_float(value, default: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v


def set_broadcast_speed(gate_rate: float, bulk_rate: float) -> dict:
    """تنظیم سرعت از پنل ادمین — بشكل لحظتی و محفوظ در دیتابیس.

    # v6.0: bulk از ۰.۲ تا ۱۲ قابل تنظیم است؛ گیت تعاملی جداگانه باقی می‌ماند.
    """
    import bot_sender

    try:
        gate_rate = float(gate_rate)
        bulk_rate = float(bulk_rate)
    except (TypeError, ValueError):
        raise AppError("VALIDATION_ERROR", "مقادیر سرعت باید اعدامی معتبر باشند.", 422)
    if not (0.5 <= gate_rate <= bot_sender.MAX_GATE_RATE):
        raise AppError("VALIDATION_ERROR",
                       f"نرخ کل باید بین ۰.۵ و {bot_sender.MAX_GATE_RATE} پیام/ثانیه باشد (زیر نرخ پایهٔ بله).", 422)
    if not (0.2 <= bulk_rate <= bot_sender.MAX_BULK_RATE):
        raise AppError("VALIDATION_ERROR",
                       f"نرخ پخش باید بین ۰.۲ و ۱۲ پیام/ثانیه باشد.", 422)
    db.kv_set(_SPEED_KEY_GATE, f"{gate_rate:.2f}")
    db.kv_set(_SPEED_KEY_BULK, f"{bulk_rate:.2f}")
    bot_sender.set_gate_rate(gate_rate)
    bot_sender.set_bulk_rate(bulk_rate)
    log.info("broadcast speed set: gate=%.2f bulk=%.2f", gate_rate, bulk_rate)
    return broadcast_speed()


def apply_saved_broadcast_speed() -> None:
    """در استارت‌آپ، مقادیر ذخیره‌شده در دیتابیس را روی گیت اعمال می‌کند."""
    import bot_sender

    try:
        g = db.kv_get(_SPEED_KEY_GATE)
        b = db.kv_get(_SPEED_KEY_BULK)
        if g:
            bot_sender.set_gate_rate(float(g))
        if b:
            bot_sender.set_bulk_rate(float(b))
        log.info("broadcast speed restored: %s", bot_sender.sender_speed())
    except Exception:
        log.exception("could not restore saved broadcast speed")


def broadcast_status(job_id: str) -> dict:
    j = db.row("SELECT * FROM broadcast_jobs WHERE id=?", (job_id,))
    if not j:
        raise AppError("NOT_FOUND", "پخش پیدا نشد.", 404)
    counts = {r["status"]: r["n"] for r in db.rows(
        "SELECT status,COUNT(*) AS n FROM broadcast_targets WHERE job_id=? GROUP BY status", (job_id,))}
    return {**_job_view(j), "status_counts": {key: counts.get(key, 0) for key in
            ("pending", "ok", "blocked", "failed_network", "failed_payload", "failed_undelivered")}}


def recover_jobs() -> None:
    """پس از ری‌استارت، jobهای نیمه‌کاره را «interrupted» علامت می‌زند."""
    db.execute("UPDATE broadcast_jobs SET status='interrupted', finished_at=? WHERE status='running'", (iso(),))


# ---------------- بکاپ ----------------
def backup_info() -> dict:
    size = os.path.getsize(settings.DB_PATH) if os.path.exists(settings.DB_PATH) else 0
    return {"last_backup_at": db.kv_get("last_backup_at"), "db_size_bytes": size, "schedule": "هر شب ساعت ۰۳:۰۰ (به وقت تهران)",
            "users": db.scalar("SELECT COUNT(*) FROM users"), "path": settings.DB_PATH}


def backup_now(send: bool = True) -> dict:
    """کپی سازگار با WAL از طریق sqlite backup API و ارسال به چت ادمین در بله (همان مسیر بکاپ شبانه)."""
    name = f"backup-{now().strftime('%Y%m%d-%H%M%S')}.db"
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        dst = sqlite3.connect(tmp)
        try:
            db.conn().backup(dst)
        finally:
            dst.close()
        size = os.path.getsize(tmp)
        if send:
            if not settings.ADMIN_ID:
                raise AppError("ADMIN_NOT_CONFIGURED", "ADMIN_ID تنظیم نشده است.", 503)
            bale_api.send_document(settings.ADMIN_ID, tmp, name, caption=f"🗄 بکاپ دیتابیس — {jalali(iso(), True)}")
        db.kv_set("last_backup_at", iso())
        return {"sent": send, "filename": name, "size_bytes": size}
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


# ---------------- هدیه‌ها و تراکنش‌ها (هم‌سکیمای ربات) ----------------
def gifts() -> list[dict]:
    rs = db.rows("SELECT * FROM gift_codes ORDER BY created_at DESC LIMIT 100")
    return [{"code": r["code"], "days": r["days"], "max_uses": r["max_uses"], "used_count": r["used_count"],
             "created_at": r["created_at"], "status": "done" if r["used_count"] >= r["max_uses"] else "open"} for r in rs]


def create_gift(days: int, max_uses: int, code: str | None = None) -> dict:
    if not 1 <= days <= 3650:
        raise AppError("VALIDATION_ERROR", "تعداد روز باید بین ۱ و ۳۶۵۰ باشد.", 422)
    if not 1 <= max_uses <= 10000:
        raise AppError("VALIDATION_ERROR", "سقف استفاده باید بین ۱ و ۱۰۰۰۰ باشد.", 422)
    import secrets as _secrets
    import string as _string
    code = (code or "").strip().upper() or ("GIFT" + "".join(_secrets.choice(_string.digits) for _ in range(6)))
    if not 4 <= len(code) <= 24 or not all(c in _string.ascii_letters + _string.digits + "-_" for c in code):
        raise AppError("VALIDATION_ERROR", "کد هدیه فقط حروف/رقم انگلیسی (۴ تا ۲۴ کاراکتر) باشد.", 422)
    if db.row("SELECT 1 FROM gift_codes WHERE code=?", (code,)):
        raise AppError("VALIDATION_ERROR", "این کد قبلاً ساخته شده است.", 422)
    db.execute("INSERT INTO gift_codes (code, days, max_uses) VALUES(?,?,?)", (code, days, max_uses))
    return {"code": code, "days": days, "max_uses": max_uses}


def transactions(page: int = 1, per: int = 30) -> dict:
    page = max(1, page)
    total = db.scalar("SELECT COUNT(*) FROM transactions", (), 0)
    rs = db.rows("""SELECT t.*, u.first_name, u.last_name, u.username FROM transactions t
                    LEFT JOIN users u ON u.user_id=t.user_id
                    ORDER BY t.id DESC LIMIT ? OFFSET ?""", (per, (page - 1) * per))
    TYPE_FA = {"purchase": "خرید VIP", "gift": "کد هدیه", "admin_vip_add": "افزودن توسط ادمین",
               "admin_vip_remove": "کاهش توسط ادمین", "wheel": "گردونه شانس", "trial": "هدیهٔ ورود"}
    items = [{"id": r["id"], "user": {"id": r["user_id"], "name": display_name(r) if (r.get("first_name") or r.get("last_name") or r.get("username")) else str(r["user_id"]),
                                        "username": r.get("username"), "avatar": avatars.url_for(r["user_id"])},
              "type": r["type"], "type_fa": TYPE_FA.get(r["type"], r["type"]), "amount": r["amount"],
              "days": r.get("days") or 0, "created_at": r["timestamp"]} for r in rs]
    return {"items": items, "total": total, "page": page, "pages": max(1, -(-total // per))}


def snoop_overview(user_id: int) -> dict:  # برای ری‌یوز در پیام‌های ادمین ربات
    return snoop.quick_stats(user_id)


# ---------------- v4.3: چالش فضول‌گیر برتر (هم‌کلید با منوی شیشه‌ای ربات) ----------------
# وضعیت/شمارش از همان کلیدهای settings ربات (challenge_status/challenge_start_utc/...)
# خوانده می‌شود؛ حلقهٔ challenge_loop ربات هر ۶۰ ثانیه پالس می‌زند و «شروع شمارش»،
# «پایان + تسویهٔ جوایز» را خودش انجام می‌دهد. مینی‌اپ فقط وضعیت را می‌سازد/می‌خواند.
_CHAL_FMT = "%Y-%m-%d %H:%M:%S"  # UTC naive — دقیقاً مثل ربات


def _chal_get(key: str, default: str = "") -> str:
    v = bot_settings.get(key)
    return v if v is not None else default


def _chal_get_int(key: str, default: int) -> int:
    return bot_settings.get_int(key, default)


def _chal_window() -> tuple[str, str] | None:
    s, e = _chal_get("challenge_start_utc"), _chal_get("challenge_end_utc")
    if not s or not e:
        return None
    try:
        from datetime import datetime as _dt
        _dt.strptime(s, _CHAL_FMT), _dt.strptime(e, _CHAL_FMT)
        return s, e
    except ValueError:
        return None


def challenge_view() -> dict:
    status = _chal_get("challenge_status")
    win = _chal_window()
    from datetime import datetime as _dt, timezone as _tz
    from services import challenge_ops
    state = challenge.snapshot()
    token = challenge.run_id(state)
    cfg = challenge_ops.config(token) if token else {}
    out = {"id": token, "status": status or "idle", "hours": _chal_get_int("challenge_hours", 24), "reward_days": _chal_get_int("challenge_reward_days", 3), "top": [],
           "reward_type": (_chal_get("challenge_reward_type", "") or "vip").strip(), "reward_amount": _chal_get_int("challenge_reward_amount", 0),
           "announce_text": _chal_get("challenge_announce_text", ""), "start_time": _chal_get("challenge_start_time", "00:00"),
           "start_day": _chal_get("challenge_start_day", ""), "config": cfg}
    if token:
        out["participants"] = challenge_ops.participants(token, 100)["total"]
        out["joined_count"] = challenge_ops.joined_count(token)
        out["payments"] = {key:int(db.scalar("SELECT COUNT(*) FROM challenge_payments WHERE challenge_id=? AND status=?",(token,key),0)) for key in ("paid","pending","failed")}
        out["payment_attempts"] = db.rows("SELECT user_id,amount_toman,status,tracking_code,created_at,paid_at,last_error FROM challenge_payments WHERE challenge_id=? ORDER BY id DESC LIMIT 100",(token,))
        out["awards"] = challenge_ops.awards(token)
        out["audit"] = challenge_ops.audit(token,50)
        out["fraud"] = challenge_ops.fraud_report(token)
        out["deliveries"] = challenge_ops.delivery_counts(token)
        out["registration_open"] = challenge_ops.registration_open(token)
    if win:
        out["start_utc"], out["end_utc"] = win
        try:
            st = _dt.strptime(win[0], _CHAL_FMT).replace(tzinfo=_tz.utc)
            en = _dt.strptime(win[1], _CHAL_FMT).replace(tzinfo=_tz.utc)
            out["start_at"], out["end_at"] = st.isoformat(), en.isoformat()
            out["start_time"] = st.astimezone(TEHRAN).strftime("%H:%M")
            target = st if status == "scheduled" else en
            if status in ("scheduled", "active"):
                out["remaining_sec"] = max(0, int((target - now()).total_seconds()))
        except ValueError:
            pass
    if token and status in ("scheduled", "active", "paused") and win:
        out["top"] = [{"id": r["owner_id"], "name": display_name(r), "username": r.get("username"),
                       "avatar": avatars.url_for(r["owner_id"]), "snoops": r["score"], "raw_snoops": r["snoops"]}
                      for r in challenge_ops.leaderboard(token, 50) if int(r.get("score",0))>0][:10]
    out["history"] = challenge_ops.history(20)
    return out


def _challenge_standings(start_utc: str, end_utc: str, limit: int = 10) -> list[dict]:
    state = challenge.snapshot()
    token = challenge.run_id(state)
    if token:
        return [{"id": r["owner_id"], "name": display_name(r), "username": r.get("username"), "avatar": avatars.url_for(r["owner_id"]), "snoops": r["score"]}
                for r in challenge_ops.leaderboard(token, limit*5) if int(r.get("score",0))>0][:limit]
    return []


def challenge_start(hours: int, reward_days: int = 0, reward_type: str = "vip",
                    reward_amount: int = 0, announce_text: str = "", start_time: str = "00:00",
                    start_day: str | None = None, entry_fee_toman: int = 0,
                    eligibility: str = "all", new_user_days: int = 30,
                    eligible_user_ids: list[int] | None = None,
                    prizes: dict | None = None, rules_text: str = "", actor_id: int | None = None,
                    min_participants: int = 0) -> dict:
    if not (1 <= int(hours) <= 168):
        raise AppError("VALIDATION_ERROR", "مدت چالش باید بین ۱ تا ۱۶۸ ساعت باشد.", 422)
    if not (0 <= int(entry_fee_toman) <= 2_000_000_000):
        raise AppError("VALIDATION_ERROR", "هزینهٔ ورود باید صفر یا مبلغ معتبری به تومان باشد.", 422)
    if not (0 <= int(min_participants) <= 100_000):
        raise AppError("VALIDATION_ERROR", "حداقل شرکت‌کنندگان باید بین صفر تا ۱۰۰٬۰۰۰ باشد.", 422)
    if eligibility not in ("all", "vip", "new", "custom"):
        raise AppError("VALIDATION_ERROR", "گروه واجد شرایط معتبر نیست.", 422)
    if not (1 <= int(new_user_days) <= 3650):
        raise AppError("VALIDATION_ERROR", "بازهٔ تازه‌واردها باید بین ۱ تا ۳۶۵۰ روز باشد.", 422)
    ids = sorted(set(int(x) for x in (eligible_user_ids or []) if int(x) > 0))
    if eligibility == "custom" and not ids:
        raise AppError("VALIDATION_ERROR", "برای گروه سفارشی حداقل یک شناسهٔ کاربری لازم است.", 422)
    reward_map = {}
    for rank in (1, 2, 3):
        raw = (prizes or {}).get(str(rank), (prizes or {}).get(rank, {})) or {}
        vals = {"xp": int(raw.get("xp", 0) or 0), "vip_days": int(raw.get("vip_days", 0) or 0),
                "cash_toman": int(raw.get("cash_toman", 0) or 0)}
        if any(v < 0 or v > 2_000_000_000 for v in vals.values()):
            raise AppError("VALIDATION_ERROR", "مقادیر جایزهٔ هر رتبه باید غیرمنفی و در محدودهٔ مجاز باشند.", 422)
        if vals["vip_days"] > 3650:
            raise AppError("VALIDATION_ERROR", "حداکثر جایزهٔ VIP برای هر رتبه ۳۶۵۰ روز است.", 422)
        reward_map[str(rank)] = vals
    announce = str(announce_text or "").strip()
    rules = str(rules_text or "").strip()
    if len(announce) > 3000 or len(rules) > 3000:
        raise AppError("VALIDATION_ERROR", "متن اعلان و قوانین هرکدام حداکثر ۳۰۰۰ نویسه هستند.", 422)
    status = _chal_get("challenge_status")
    if status in ("scheduled", "active", "paused"):
        raise AppError("BUSY", "یک چالش در جریان است؛ اول آن را لغو کنید.", 409)
    start_time = challenge.normalize_start_time(start_time)
    day_arg = challenge.normalize_start_day(start_day, now()) if start_day not in (None, "") else None
    start_s, end_s, start_teh, _ = challenge.window(now(), hours, start_time, start_day=day_arg)
    config = {"entry_fee_toman": int(entry_fee_toman), "min_participants": int(min_participants), "eligibility": eligibility, "new_user_days": int(new_user_days),
              "eligible_user_ids": ids, "prizes": reward_map, "tie_rule": "split_each_rank", "rules_text": rules,
              "registration_open": True,
              "announce_text": announce, "start_utc": start_s, "end_utc": end_s, "start_time": start_time,
              "start_day": day_arg or start_teh.date().isoformat(), "hours": int(hours)}
    challenge.schedule({"challenge_start_utc": start_s, "challenge_end_utc": end_s,
        "challenge_start_time": start_time, "challenge_hours": int(hours), "challenge_start_day": config["start_day"],
        "challenge_reward_days": int(reward_map["1"]["vip_days"]), "challenge_reward_type": "multi",
        "challenge_reward_amount": int(reward_map["1"]["cash_toman"]), "challenge_announce_text": announce,
        "challenge_announce_pending": "1", "challenge_date": start_teh.date().isoformat(),
        "challenge_config_json": json.dumps(config, ensure_ascii=False)})
    run_id=challenge.run_id(challenge.snapshot())
    challenge_ops._audit(run_id,int(actor_id or settings.ADMIN_ID),"challenge_created",details={"entry_fee_toman":int(entry_fee_toman),"eligibility":eligibility,"prizes":reward_map})
    log.info("challenge scheduled %s .. %s (%sh fee=%s)", start_s, end_s, hours, entry_fee_toman)
    return challenge_view()


def _challenge_refund_followups(challenge_id: str, prepared_text: str = "") -> None:
    """Send admin-approved, traceable manual-refund instructions only to confirmed payers."""
    intro=(prepared_text or "متأسفانه این دوره از چالش لغو شد؛ هزینهٔ ورود شما برای بازپرداخت دستی پیگیری می‌شود.").strip()
    for char in ("\\","*","_","[","]","`"):
        intro=intro.replace(char,"\\"+char)
    for payer in challenge_ops.refund_followup_targets(challenge_id):
        code = payer.get("tracking_code") or "—"
        text = ("⚠️ *اطلاعیهٔ لغو چالش فضول‌گیر برتر*\n\n"
                f"{intro}\n\n"
                f"🧾 کد پیگیری پرداخت: *{code}*\n"
                f"💰 مبلغ پرداخت‌شده: *{int(payer.get('amount_toman') or 0):,} تومان*\n\n"
                f"لطفاً همین کد را برای پیگیری بازپرداخت به پشتیبانی با شناسهٔ `{settings.ADMIN_ID}` ارسال کنید.\n"
                "این پیام تأیید بازپرداخت نیست؛ بازپرداخت به‌صورت دستی پیگیری می‌شود.")
        did=challenge_ops.register_delivery(challenge_id,int(payer["user_id"]),"refund-followup",text)
        sent=challenge_ops.send_delivery(did)
        challenge_ops.mark_refund_notice(challenge_id,int(payer["user_id"]),"contact_notified" if sent else "notice_failed")


def challenge_cancel(actor_id: int | None = None, refund_message: str = "") -> dict:
    state=challenge.snapshot(); token=challenge.run_id(state)
    if not token:
        return challenge_view()
    challenge.cancel()
    try:
        challenge_ops._audit(token, int(actor_id or settings.ADMIN_ID), "cancelled")
        threading.Thread(target=_challenge_refund_followups,args=(token,refund_message),daemon=True).start()
    except Exception as exc:
        log.error("challenge refund notices could not be queued: %s",exc)
    log.info("challenge cancelled by superadmin")
    return challenge_view()


def _challenge_minimum_cancel_notices(run_id: str, participants: int, minimum: int, paid_message: str) -> None:
    paid_ids={int(row["user_id"]) for row in challenge_ops.refund_followup_targets(run_id)}
    free_text=(f"⚠️ چالش فضول‌گیر برتر لغو شد؛ حدنصاب {minimum} نفر بود اما {participants} ثبت‌نام قطعی انجام شد. "
               "ممنون که آمادهٔ رقابت بودی؛ برای دورهٔ بعدی همراه ما باش. 🕵️🏆")
    for row in db.rows("SELECT user_id FROM challenge_entries WHERE challenge_id=? AND status='joined' AND excluded=0",(run_id,)):
        uid=int(row["user_id"])
        if uid in paid_ids: continue
        did=challenge_ops.register_delivery(run_id,uid,"minimum-cancel",free_text)
        challenge_ops.send_delivery(did)
    _challenge_refund_followups(run_id,paid_message)


def challenge_auto_cancel_minimum(run_id: str, participants: int, minimum: int) -> None:
    details={"participants":int(participants),"minimum":int(minimum),"reason":"minimum_not_met"}
    challenge_ops._audit(run_id,0,"auto_cancel_minimum",details=details)
    challenge_ops.save_result(run_id,details)
    message=(f"حدنصاب شروع چالش تأمین نشد: {participants} نفر ثبت‌نام قطعی کردند، در حالی‌که حداقل لازم {minimum} نفر بود. "
             "چالش لغو شد؛ لطفاً کد پیگیری پرداخت خود را برای پیگیری بازپرداخت دستی به پشتیبانی ارسال کنید.")
    threading.Thread(target=_challenge_minimum_cancel_notices,args=(run_id,participants,minimum,message),daemon=True).start()
    log.info("challenge %s auto-cancelled: minimum %s, actual %s",run_id,minimum,participants)


def challenge_edit(run_id: str, start_time: str, start_day: str | None, hours: int | None,
                   announce_text: str, rules_text: str, actor_id: int,
                   min_participants: int | None = None) -> dict:
    state=challenge.snapshot()
    if challenge.run_id(state)!=run_id or state.get("challenge_status")!="scheduled":
        raise AppError("CHALLENGE_LOCKED","فقط چالش زمان‌بندی‌شده قابل ویرایش است.",409)
    cfg=challenge_ops.config(run_id)
    if not cfg: raise AppError("NOT_FOUND","تنظیمات چالش پیدا نشد.",404)
    if db.scalar("SELECT COUNT(*) FROM challenge_payments WHERE challenge_id=? AND status='paid'",(run_id,),0):
        raise AppError("PAID_ENTRIES_LOCKED","پس از دریافت پرداخت، تغییرات چالش قفل می‌شود.",409)
    hh=int(hours or cfg.get("hours",24))
    if not 1<=hh<=168: raise AppError("VALIDATION_ERROR","مدت چالش باید ۱ تا ۱۶۸ ساعت باشد.",422)
    minimum=int(cfg.get("min_participants",0) if min_participants is None else min_participants)
    if not 0<=minimum<=100_000: raise AppError("VALIDATION_ERROR","حداقل شرکت‌کنندگان باید بین صفر تا ۱۰۰٬۰۰۰ باشد.",422)
    tm=challenge.normalize_start_time(start_time or cfg.get("start_time","00:00"))
    day=challenge.normalize_start_day(start_day or cfg.get("start_day"),now())
    start_s,end_s,start_teh,_=challenge.window(now(),hh,tm,start_day=day)
    announce=str(announce_text or cfg.get("announce_text","")).strip()
    rules=str(rules_text or cfg.get("rules_text","")).strip()
    cfg.update({"start_utc":start_s,"end_utc":end_s,"start_time":tm,"start_day":day,"hours":hh,
                "min_participants":minimum,"announce_text":announce,"rules_text":rules})
    challenge_ops.update_run_config(run_id,cfg,actor_id)
    for key,value in (("challenge_start_utc",start_s),("challenge_end_utc",end_s),
        ("challenge_start_time",tm),("challenge_start_day",day),("challenge_hours",hh),
        ("challenge_announce_text",announce),("challenge_date",start_teh.date().isoformat())):
        bot_settings.set_value(key,value)
    bot_settings.set_value("challenge_announce_pending","1")
    bot_settings.set_value("challenge_settlement_id","")
    challenge_ops._audit(run_id,actor_id,"challenge_edited",details={"start_utc":start_s,"end_utc":end_s,"hours":hh})
    return challenge_view()


def challenge_set_registration(run_id: str, is_open: bool, actor_id: int) -> dict:
    state=challenge.snapshot()
    if challenge.run_id(state)!=run_id or state.get("challenge_status") not in ("scheduled","active","paused"):
        raise AppError("CHALLENGE_STATE","ثبت‌نام فقط برای چالش زمان‌بندی‌شده یا در حال اجرا قابل تغییر است.",409)
    cfg=challenge_ops.config(run_id)
    cfg["registration_open"]=bool(is_open)
    db.execute("UPDATE challenge_runs SET config_json=? WHERE challenge_id=?",(json.dumps(cfg,ensure_ascii=False),run_id))
    challenge_ops._audit(run_id,actor_id,"registration_opened" if is_open else "registration_closed",details={"registration_open":bool(is_open)})
    return challenge_view()


def challenge_extend(run_id: str, hours: int, actor_id: int) -> dict:
    from datetime import datetime, timedelta, timezone
    state=challenge.snapshot()
    if challenge.run_id(state)!=run_id or state.get("challenge_status") not in ("active","paused"):
        raise AppError("CHALLENGE_STATE","تمدید فقط برای چالش در حال اجرا یا مکث‌شده ممکن است.",409)
    hours=int(hours)
    if not 1<=hours<=168: raise AppError("VALIDATION_ERROR","تمدید باید بین ۱ تا ۱۶۸ ساعت باشد.",422)
    end=state.get("challenge_end_utc","")
    try: new_end=(datetime.strptime(end,"%Y-%m-%d %H:%M:%S")+timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError: raise AppError("CHALLENGE_STATE","زمان پایان چالش معتبر نیست.",409)
    cfg=challenge_ops.config(run_id); cfg["end_utc"]=new_end
    cfg["hours"]=int(cfg.get("hours",state.get("challenge_hours",24)) or 24)+hours
    with db.tx() as c:
        c.execute("UPDATE settings SET value=? WHERE key='challenge_end_utc'",(new_end,))
        c.execute("UPDATE settings SET value=? WHERE key='challenge_hours'",(str(cfg["hours"]),))
        c.execute("UPDATE challenge_runs SET config_json=? WHERE challenge_id=?",(json.dumps(cfg,ensure_ascii=False),run_id))
        c.execute("INSERT INTO challenge_audit(challenge_id,actor_id,action,details,created_at) VALUES(?,?,?,?,?)",
                  (run_id,int(actor_id),"challenge_extended",json.dumps({"hours_added":hours,"end_utc":new_end},ensure_ascii=False),iso()))
    return challenge_view()


_CHALLENGE_FINISH_LOCK=threading.Lock()
_CHALLENGE_FINISH_JOBS:set[str]=set()


def _finish_challenge_worker(run_id: str) -> None:
    try:
        from bot_challenge import _challenge_finish_and_settle
        result=_challenge_finish_and_settle(run_id)
        if not result: log.info("challenge %s finish-now worker found settlement already claimed",run_id)
    except Exception:
        log.exception("manual challenge finish failed for %s",run_id)
        try: challenge_ops._audit(run_id,0,"finish_now_failed")
        except Exception: pass
    finally:
        with _CHALLENGE_FINISH_LOCK: _CHALLENGE_FINISH_JOBS.discard(run_id)


def challenge_finish_now(run_id: str, actor_id: int) -> dict:
    state=challenge.snapshot()
    if challenge.run_id(state)!=run_id or state.get("challenge_status")!="active":
        raise AppError("CHALLENGE_STATE","پایان فوری فقط برای چالش فعال ممکن است.",409)
    pending=int(db.scalar("SELECT COUNT(*) FROM challenge_payments WHERE challenge_id=? AND status='pending'",(run_id,),0) or 0)
    if pending:
        raise AppError("PENDING_PAYMENTS","پیش از پایان فوری، پرداخت‌های در انتظار را تعیین تکلیف کنید.",409,{"pending":pending})
    cfg=challenge_ops.config(run_id); cfg["registration_open"]=False
    db.execute("UPDATE challenge_runs SET config_json=? WHERE challenge_id=?",(json.dumps(cfg,ensure_ascii=False),run_id))
    challenge_ops._audit(run_id,actor_id,"registration_closed_for_finish",details={"registration_open":False})
    with _CHALLENGE_FINISH_LOCK:
        if run_id in _CHALLENGE_FINISH_JOBS:
            raise AppError("BUSY","پایان چالش از قبل در صف اجراست.",409)
        _CHALLENGE_FINISH_JOBS.add(run_id)
    challenge_ops._audit(run_id,actor_id,"finish_now_requested")
    threading.Thread(target=_finish_challenge_worker,args=(run_id,),name=f"challenge-finish-{run_id[:8]}",daemon=True).start()
    return {"status":"finishing","run_id":run_id}


def challenge_test_message(actor_id: int, message_type: str, announce_text: str = "", hours: int = 24,
                           start_time: str = "00:00", start_day: str | None = None,
                           prizes: dict | None = None, entry_fee_toman: int = 0,
                           min_participants: int = 0, rules_text: str = "", run_id: str | None = None) -> dict:
    if not settings.ADMIN_ID: raise AppError("ADMIN_NOT_CONFIGURED","ADMIN_ID تنظیم نشده است.",503)
    from services import challenge_ops
    cfg=challenge_ops.config(run_id) if run_id else {}
    start_time=challenge.normalize_start_time(start_time or cfg.get("start_time","00:00"))
    day=challenge.normalize_start_day(start_day or cfg.get("start_day") or "1",now())
    start_s,end_s,_,_=challenge.window(now(),hours,start_time,start_day=day)
    cfg.update({"hours":int(hours),"start_time":start_time,"start_day":day,"start_utc":start_s,"end_utc":end_s,
                "entry_fee_toman":int(entry_fee_toman if entry_fee_toman is not None else cfg.get("entry_fee_toman",0) or 0),
                "min_participants":int(min_participants if min_participants is not None else cfg.get("min_participants",0) or 0),
                "rules_text":rules_text if rules_text is not None else cfg.get("rules_text","")})
    if prizes is not None: cfg["prizes"]=prizes
    if message_type=="registration":
        template=announce_text or cfg.get("announce_text","") or challenge_ops.default_announcement_template()
        text=challenge_ops.render_announcement(template,run_id,cfg)
    elif message_type=="start": text=challenge_ops.start_announcement(int(cfg.get("hours",hours)))
    elif message_type=="winner":
        prize=(cfg.get("prizes") or {}).get("1",{})
        text=challenge_ops.winner_announcement(1,"نمونهٔ برنده",123,prize)
    elif message_type=="results":
        prize=(cfg.get("prizes") or {}).get("1",{})
        text=challenge_ops.results_announcement([{"rank":1,"name":"نمونهٔ برنده","score":123,"prize":prize}])
    else: raise AppError("VALIDATION_ERROR","نوع پیام آزمایشی نامعتبر است.",422)
    try:
        bale_api.send_message(settings.ADMIN_ID,text,level=bot_sender.NORMAL,parse_mode="Markdown")
    except Exception as exc:
        if run_id: challenge_ops._audit(run_id,actor_id,"test_message_failed",details={"type":message_type,"error":str(exc)[:200]})
        raise AppError("DELIVERY_FAILED","ارسال آزمایشی به سوپرادمین ناموفق بود.",502) from exc
    if run_id: challenge_ops._audit(run_id,actor_id,"test_message_sent",details={"type":message_type})
    return {"sent":True,"message_type":message_type,"recipient":settings.ADMIN_ID}


def challenge_alerts(run_id: str, state: dict) -> None:
    """Emit de-duplicated lifecycle/payment alerts to the superadmin."""
    from datetime import datetime, timezone
    if not settings.ADMIN_ID: return
    status=state.get("challenge_status")
    try:
        start=datetime.strptime(state.get("challenge_start_utc", ""),"%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        end=datetime.strptime(state.get("challenge_end_utc", ""),"%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError: return
    current=now(); joined=challenge_ops.joined_count(run_id)
    cfg=challenge_ops.config(run_id); minimum=int(cfg.get("min_participants",0) or 0)
    pending=int(db.scalar("SELECT COUNT(*) FROM challenge_payments WHERE challenge_id=? AND status='pending'",(run_id,),0) or 0)
    candidates=[]
    def near(label,target,remaining):
        windows=((86400,3600,"۲۴ ساعت"),(3600,900,"یک ساعت"),(900,0,"۱۵ دقیقه"))
        for upper,lower,label_fa in windows:
            if lower<remaining<=upper:
                key=f"{label}_{target.strftime('%Y%m%d%H%M')}_{upper}"
                if challenge_ops.claim_alert(run_id,key):
                    word="شروع" if label=="starts" else "پایان"
                    candidates.append(f"⏰ زمان {word} چالش در کمتر از {label_fa} فرا می‌رسد.\nزمان: {target.astimezone(TEHRAN).strftime('%Y-%m-%d %H:%M')} تهران")
                break
    if status=="scheduled":
        left=(start-current).total_seconds(); near("starts",start,left)
        if minimum and joined<minimum and 0<left<=3600 and challenge_ops.claim_alert(run_id,"minimum_shortfall"):
            candidates.append(f"⚠️ حدنصاب چالش نزدیک شروع هنوز تکمیل نشده است: {joined}/{minimum} ثبت‌نام قطعی.")
        if pending>=5 and 0<left<=86400 and challenge_ops.claim_alert(run_id,"pending_payments"):
            candidates.append(f"💳 {pending} پرداخت چالش در انتظار تأیید است؛ نزدیک زمان شروع بازبینی کنید.")
    elif status=="active":
        near("ends",end,(end-current).total_seconds())
        if pending>=5 and challenge_ops.claim_alert(run_id,"pending_payments"):
            candidates.append(f"💳 {pending} پرداخت چالش در انتظار تأیید است.")
    for msg in candidates:
        challenge_ops._audit(run_id,0,"admin_alert_sent",details={"text":msg})
        threading.Thread(target=_send_challenge_admin_message,args=(msg,),daemon=True).start()


def _send_challenge_admin_message(text: str) -> None:
    try: bale_api.send_message(settings.ADMIN_ID,text,level=bot_sender.NORMAL)
    except Exception: log.exception("could not send challenge alert to superadmin")


def challenge_pause(actor_id: int) -> dict:
    token=challenge.run_id(challenge.snapshot())
    if not token: raise AppError("NOT_FOUND","چالش فعالی نیست.",404)
    return challenge_ops.pause_run(token,actor_id)


def challenge_resume(actor_id: int) -> dict:
    token=challenge.run_id(challenge.snapshot())
    if not token: raise AppError("NOT_FOUND","چالش فعالی نیست.",404)
    return challenge_ops.resume_run(token,actor_id)


def challenge_participants(run_id: str, limit: int = 500, offset: int = 0) -> dict:
    return challenge_ops.participants(run_id,limit,offset)


def challenge_history(limit: int = 50) -> list[dict]:
    return challenge_ops.history(limit)


def challenge_audit(run_id: str, limit: int = 200) -> list[dict]:
    return challenge_ops.audit(run_id,limit)


def challenge_retry_delivery(run_id: str, user_id: int | None = None) -> dict:
    return challenge_ops.retry_failed(run_id,user_id)


def challenge_adjust_score(run_id: str, user_id: int, delta: int, reason: str, actor_id: int) -> dict:
    return challenge_ops.adjust_score(run_id,user_id,delta,reason,actor_id)


def challenge_exclude(run_id: str, user_id: int, reason: str, actor_id: int) -> dict:
    challenge_ops.exclude_participant(run_id,user_id,reason,actor_id)
    return {"excluded": True}


def challenge_mark_cash_paid(run_id: str, user_id: int, actor_id: int, note: str = "") -> dict:
    result=challenge_ops.record_cash_paid(run_id,user_id,actor_id,note)
    row=db.row("SELECT cash_toman,rank,xp,vip_days FROM challenge_awards WHERE challenge_id=? AND user_id=?",(run_id,user_id)) or {}
    msg=("🎉 *تبریک! جایزهٔ نقدی چالش فضول‌گیر برتر برای شما پرداخت شد.*\n\n"
         f"🏅 رتبه: {row.get('rank','—')}\n💰 مبلغ: {int(row.get('cash_toman') or 0):,} تومان\n"
         "از همراهی و رقابت هیجان‌انگیزت ممنونیم! 🕵️🏆")
    did=challenge_ops.register_delivery(run_id,user_id,"cash-paid",msg)
    challenge_ops.send_delivery(did)
    return result


# ---------------- v4.3: کانال‌های اجباری (جدول forced_channels ربات) ----------------
def forced_channels() -> dict:
    try:
        rows = db.rows("SELECT channel_id, channel_name, invite_link, target, added_at FROM forced_channels ORDER BY added_at")
    except Exception:
        rows = []
    items = []
    for r in rows:
        cid = str(r.get("channel_id") or "")
        try:
            joins = db.scalar("SELECT COUNT(*) FROM channel_joins WHERE channel_username=?", (cid,), 0)
        except Exception:
            joins = 0  # جدول شمارش عضویت ربات ممکن است هنوز ساخته نشده باشد
        tgt = int(r.get("target") or 0)
        items.append({"id": cid, "title": r.get("channel_name") or cid,
                      "url": (r.get("invite_link") or "").strip(), "target": tgt,
                      "joins": joins, "added_at": r.get("added_at"),
                      "percent": (min(100, round(joins * 100 / tgt)) if tgt > 0 else None)})
    enabled = True
    try:
        import config as _legacy
        enabled = bool(getattr(_legacy, "FORCE_JOIN_ENABLED", True))
    except Exception:
        pass
    return {"enabled": enabled, "items": items}


def add_forced_channel(channel_id: str, title: str, target: int = 0) -> dict:
    """v4.7: افزودن کانال اجباری با همان جریان پنل شیشه‌ای ربات:
    ۱) getChat برای گرفتن شناسهٔ عددی + عنوان + لینک دعوت؛
    ۲) تأیید اینکه ربات در کانال **ادمین** است (وگرنه چک عضویت ممکن نیست)؛
    ۳) ذخیرهٔ همان فرمت ربات (شناسهٔ عددی -100… + invite_link).
    قبلاً متن خام بدون @ و بدون لینک ذخیره می‌شد و چک عضویت همیشه خطا می‌داد."""
    from services import channels as channels_svc

    channel_id = (channel_id or "").strip()
    title = (title or "").strip()
    if not channel_id:
        raise AppError("VALIDATION_ERROR", "شناسهٔ کانال را وارد کنید (@username یا شناسهٔ عددی).", 422)
    if channel_id.startswith("@"):
        channel_id = channel_id.lstrip("@")
    if len(channel_id) < 3:
        raise AppError("VALIDATION_ERROR", "شناسهٔ کانال معتبر نیست.", 422)
    target = max(0, int(target or 0))
    if db.row("SELECT 1 FROM forced_channels WHERE channel_id=?", (channel_id,)):
        raise AppError("VALIDATION_ERROR", "این کانال قبلاً اضافه شده است.", 422)

    # ۱) اطلاعات کانال از API بله (مثل fetch_channel_info ربات)
    probe = channel_id if channel_id.startswith("-") else ("@" + channel_id)
    try:
        chat = bale_api.get_chat(probe) or {}
    except AppError as exc:
        raise AppError("VALIDATION_ERROR",
                       "اطلاعات کانال دریافت نشد. مطمئن شوید ربات عضو کانال است و شناسه (@username یا عددی) درست است.",
                       422, {"details": str((exc.details or {}).get("description", ""))[:120]}) from None
    api_id = str(chat.get("id") or channel_id)
    ch_title = title or chat.get("title") or channel_id
    invite_link = str(chat.get("invite_link") or "").strip()
    if not invite_link:
        uname = str(chat.get("username") or "").strip().lstrip("@")
        if uname:
            invite_link = settings.BALE_DEEPLINK_BASE + uname

    # ۲) ربات باید ادمین کانال باشد تا بتواند عضویت را بررسی کند
    try:
        me = bale_api.get_me() or {}
        bot_id = me.get("id")
        member = (bale_api.get_chat_member(api_id, bot_id) or {}) if bot_id else {}
        if member.get("status") not in ("administrator", "creator"):
            raise AppError("VALIDATION_ERROR",
                           "ربات باید در کانال «ادمین» باشد تا عضویت کاربران را بررسی کند. "
                           "ربات را ادمین کنید و دوباره امتحان کنید.", 422)
    except AppError as exc:
        if exc.code == "VALIDATION_ERROR":
            raise
        raise AppError("VALIDATION_ERROR",
                       "نمی‌توان وضعیت ربات در کانال را بررسی کرد. مطمئن شوید ربات عضو کانال است.", 422) from None

    # ۳) ذخیره — همان فرمت ربات (شناسهٔ عددی + invite_link واقعی)
    db.execute("INSERT INTO forced_channels (channel_id, channel_name, invite_link, target, added_at) VALUES(?,?,?,?,?)",
               (api_id, ch_title, invite_link, target, iso()))
    channels_svc.invalidate_cache()
    channels_svc._info.clear()
    # هم‌گام‌سازی زندهٔ لیست CHANNELS ربات (بدون ری‌استارت)
    _sync_bot_channels_reload()
    log.info("forced channel added from miniapp: %s (%s) target=%s", api_id, ch_title, target)
    return forced_channels()


def remove_forced_channel(channel_id: str) -> dict:
    from services import channels as channels_svc

    db.execute("DELETE FROM forced_channels WHERE channel_id=?", ((channel_id or "").strip(),))
    channels_svc.invalidate_cache()
    channels_svc._info.clear()
    _sync_bot_channels_reload()
    log.info("forced channel removed from miniapp: %s", channel_id)
    return forced_channels()


def _sync_bot_channels_reload() -> None:
    """بارگذاری مجدد لیست CHANNELS رباتِ در حال اجرا — کانال‌های اضافه‌شده از
    مینی‌اپ بدون ری‌استارت در اد اجباری ربات هم فعال شوند."""
    try:
        import main as legacy_main
        reload_fn = getattr(legacy_main, "load_channels_from_db", None)
        if callable(reload_fn):
            reload_fn()
    except Exception:
        pass  # ربات در این پروسس لود نشده (حالت API-only)


# ---------------- v4.3: حالت تبلیغ (پیام همگانی با دکمه‌های لینک تبلیغ) ----------------
# v5.3: قالب Markdown (هم‌سان ربات) + ارسال با parse_mode — قبلاً تگ‌های <b>/<i> خام دیده می‌شدند
_AD_TEMPLATE = ("🔔 *یه فضول روی لینک شما کلیک کرد!*\n"
                "🕒 {t}\n"
                "👤 🕵️ فضول ناشناس\n"
                "🆔 مخفی 🔒\n"
                "📎 مخفی 🔒\n\n"
                "🔍 دوست داری بدونی کی بود؟ هویت فضول‌ها فقط با VIP لو می‌ره! 👑")


def ad_broadcast(url: str, stage: str) -> dict:
    url = (url or "").strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise AppError("VALIDATION_ERROR", "لینک باید با http:// یا https:// شروع شود.", 422)
    if len(url) > 512:
        raise AppError("VALIDATION_ERROR", "لینک خیلی طولانی است.", 422)
    text = _AD_TEMPLATE.format(t=now().astimezone(TEHRAN).strftime("%Y/%m/%d - %H:%M"))
    buttons = [[{"text": "🏷️ لقب دادن", "url": url}, {"text": "✉️ پیام ناشناس", "url": url}],
               [{"text": "📊 اطلاعات فضول", "url": url}, {"text": "🎁 هدیه به فضول", "url": url}],
               [{"text": "📋 لیست فضول‌ها", "url": url}, {"text": "🏠 خانه", "url": url}]]
    markup = {"inline_keyboard": buttons}
    if stage == "preview":
        if not settings.ADMIN_ID:
            raise AppError("ADMIN_NOT_CONFIGURED", "ADMIN_ID تنظیم نشده است.", 503)
        bale_api.send_message(settings.ADMIN_ID, text + "\n\n_👁 نمونهٔ پیام تبلیغ — این متن با دکمه‌های بالا به همه ارسال می‌شود._",
                              reply_markup=markup, parse_mode="Markdown")
        return {"preview": True, "targets": _ad_targets_count()}
    if stage == "send":
        with _bc_lock:
            if db.scalar("SELECT COUNT(*) FROM broadcast_jobs WHERE status='running'"):
                raise AppError("BUSY", "یک پخش همگانی در حال اجراست؛ صبر کنید تا تمام شود.", 409)
            ids = _targets("all")
            job_id = f"ad-{int(time.time())}-{secrets.token_hex(2)}"
            db.execute("INSERT INTO broadcast_jobs(id, target, text, status, total, created_at) VALUES(?,?,?, 'running', ?, ?)",
                       (job_id, "ad", text, len(ids), iso()))
        send = lambda uid: bale_api.send_message(uid, text, reply_markup=markup, parse_mode="Markdown",  # noqa: E731
                                                 level=bot_sender.BULK)
        threading.Thread(target=_run_broadcast, args=(job_id, ids, send), name=f"adbc-{job_id}", daemon=True).start()
        return {"job_id": job_id, "total": len(ids)}
    raise AppError("VALIDATION_ERROR", "مرحلهٔ نامعتبر است.", 422)


def _ad_targets_count() -> int:
    return db.scalar("SELECT COUNT(*) FROM users WHERE COALESCE(is_banned,0)=0 AND COALESCE(blocked_by_admin,0)=0")
