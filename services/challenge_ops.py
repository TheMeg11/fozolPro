"""Persistent participant, payment, audit and prize operations for challenges."""
from __future__ import annotations

import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import settings
from services import db, legacy_bridge, vip
from services.common import AppError, TEHRAN, iso, now

FMT = "%Y-%m-%d %H:%M:%S"


def ensure_schema() -> None:
    with db.tx() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS challenge_runs (
            challenge_id TEXT PRIMARY KEY, status TEXT NOT NULL, config_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL, started_at TEXT, ended_at TEXT, paused_at TEXT,
            paused_from TEXT, result_json TEXT NOT NULL DEFAULT '{}')""")
        c.execute("""CREATE TABLE IF NOT EXISTS challenge_entries (
            challenge_id TEXT NOT NULL, user_id INTEGER NOT NULL, status TEXT NOT NULL,
            joined_at TEXT, fee_toman INTEGER NOT NULL DEFAULT 0, tracking_code TEXT,
            score_adjustment INTEGER NOT NULL DEFAULT 0, excluded INTEGER NOT NULL DEFAULT 0,
            excluded_reason TEXT NOT NULL DEFAULT '', refund_status TEXT NOT NULL DEFAULT 'not_applicable',
            PRIMARY KEY(challenge_id,user_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS challenge_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, challenge_id TEXT NOT NULL, user_id INTEGER NOT NULL,
            payload TEXT NOT NULL UNIQUE, amount_toman INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            charge_id TEXT, tracking_code TEXT UNIQUE, created_at TEXT NOT NULL, paid_at TEXT,
            last_error TEXT NOT NULL DEFAULT '')""")
        c.execute("""CREATE TABLE IF NOT EXISTS challenge_awards (
            challenge_id TEXT NOT NULL, user_id INTEGER NOT NULL, rank INTEGER NOT NULL,
            score INTEGER NOT NULL, xp INTEGER NOT NULL DEFAULT 0, vip_days INTEGER NOT NULL DEFAULT 0,
            cash_toman INTEGER NOT NULL DEFAULT 0, xp_status TEXT NOT NULL DEFAULT 'pending',
            vip_status TEXT NOT NULL DEFAULT 'pending', cash_status TEXT NOT NULL DEFAULT 'not_applicable',
            updated_at TEXT NOT NULL, PRIMARY KEY(challenge_id,user_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS challenge_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, challenge_id TEXT NOT NULL, actor_id INTEGER NOT NULL,
            action TEXT NOT NULL, target_user_id INTEGER, details TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS challenge_deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT, challenge_id TEXT NOT NULL, user_id INTEGER NOT NULL,
            kind TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL, sent_at TEXT,
            UNIQUE(challenge_id,user_id,kind))""")
        c.execute("""CREATE TABLE IF NOT EXISTS challenge_pauses (
            id INTEGER PRIMARY KEY AUTOINCREMENT, challenge_id TEXT NOT NULL,
            paused_at TEXT NOT NULL, resumed_at TEXT, previous_status TEXT NOT NULL)""")
        c.execute("CREATE INDEX IF NOT EXISTS ix_challenge_entries_run ON challenge_entries(challenge_id,status,excluded)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_challenge_payments_run ON challenge_payments(challenge_id,status)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_challenge_deliveries_status ON challenge_deliveries(challenge_id,status)")
        c.execute("""CREATE TABLE IF NOT EXISTS challenge_alerts (
            challenge_id TEXT NOT NULL, alert_key TEXT NOT NULL, created_at TEXT NOT NULL,
            PRIMARY KEY(challenge_id,alert_key))""")


def _audit(challenge_id: str, actor_id: int, action: str, target_user_id=None, details=None) -> None:
    ensure_schema()
    db.execute("INSERT INTO challenge_audit(challenge_id,actor_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?,?)",
               (challenge_id, int(actor_id or 0), action, target_user_id,
                json.dumps(details or {}, ensure_ascii=False), iso()))


def config(challenge_id: str | None = None) -> dict:
    ensure_schema()
    if not challenge_id:
        from services import challenge
        challenge_id = challenge.run_id(challenge.snapshot())
    if not challenge_id:
        return {}
    row = db.row("SELECT config_json FROM challenge_runs WHERE challenge_id=?", (challenge_id,))
    try:
        return json.loads(row["config_json"]) if row else {}
    except (ValueError, TypeError):
        return {}


def _fa_digits(value) -> str:
    return str(value).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def default_announcement_template() -> str:
    return ("🏆 *چالش فضول‌گیر برتر آغاز می‌شود!* 🕵️‍♀️\n\n"
            "🎟️ هزینهٔ ورود: *{{entry_fee}}*\n👥 حدنصاب آغاز: *{{minimum}}*\n"
            "⏳ مدت رقابت: *{{duration}}*\n🕛 شروع: {{start_date}} ساعت {{start_time}} به وقت تهران\n\n"
            "🎁 *جوایز:*\n{{prizes}}\n\n"
            "✅ برای شرکت، از منوی ربات ثبت‌نام کن؛ ورود پولی پس از تأیید پرداخت قطعی می‌شود.\n"
            "📊 فقط کلیک‌های جدید و یکتای واجد شرایط پس از ثبت‌نام حساب می‌شوند.\n"
            "🔥 تله‌ات را آماده کن و برای صدر جدول بجنگ!")


def render_announcement(template: str, challenge_id: str | None = None, cfg: dict | None = None,
                        start_utc: str | None = None, end_utc: str | None = None) -> str:
    """Interpolate supported challenge placeholders in a custom announcement."""
    from datetime import datetime, timezone
    from services.common import TEHRAN
    from services import challenge
    cfg = dict(cfg or config(challenge_id))
    state = challenge.snapshot()
    start_utc = start_utc or cfg.get("start_utc") or state.get("challenge_start_utc", "")
    end_utc = end_utc or cfg.get("end_utc") or state.get("challenge_end_utc", "")

    def local_parts(value: str):
        try:
            dt = datetime.strptime(str(value), FMT).replace(tzinfo=timezone.utc).astimezone(TEHRAN)
            return _fa_digits(dt.strftime("%Y-%m-%d")), _fa_digits(dt.strftime("%H:%M"))
        except (ValueError, TypeError):
            return "نامشخص", "نامشخص"

    start_date, start_time = local_parts(start_utc)
    end_date, end_time = local_parts(end_utc)
    prizes=[]
    names={1:"رتبهٔ اول",2:"رتبهٔ دوم",3:"رتبهٔ سوم"}
    for rank in (1,2,3):
        item=(cfg.get("prizes") or {}).get(str(rank),{}) or {}
        bits=[]
        if int(item.get("xp",0) or 0): bits.append(f"✨ {_fa_digits(item['xp'])} XP")
        if int(item.get("vip_days",0) or 0): bits.append(f"👑 {_fa_digits(item['vip_days'])} روز VIP")
        if int(item.get("cash_toman",0) or 0): bits.append(f"🧧 پاکت {_fa_digits(int(item['cash_toman']))} تومان")
        if bits:
            prizes.append(f"{('🥇','🥈','🥉')[rank-1]} *{names[rank]}:*")
            prizes.extend("  • "+bit for bit in bits)
    minimum=int(cfg.get("min_participants",0) or 0)
    fee=int(cfg.get("entry_fee_toman",0) or 0)
    values={
        "start_date":start_date,"start_time":start_time,"end_date":end_date,"end_time":end_time,
        "duration":_fa_digits(cfg.get("hours",24))+" ساعت",
        "prizes":"\n".join(prizes) if prizes else "جوایز این دوره تنظیم نشده است.",
        "entry_fee":"رایگان" if fee==0 else _fa_digits(f"{fee:,}")+" تومان",
        "minimum":"بدون حداقل ثبت‌نام" if minimum==0 else "حداقل "+_fa_digits(minimum)+" ثبت‌نام قطعی",
        "rules":cfg.get("rules_text","") or "قوانین پیش‌فرض چالش",
    }
    import re
    return re.sub(r"{{\s*([a-z_]+)\s*}}",lambda match:str(values.get(match.group(1),match.group(0))),str(template or ""))


def start_announcement(hours: int) -> str:
    return ("🚦 *شروع رسمی شمارش چالش!* 🏁\n\n"
            f"⏱️ رقابت {_fa_digits(hours)} ساعت ادامه دارد.\n"
            "📊 وضعیت زنده را با دکمهٔ چالش در منوی ربات دنبال کنید. موفق باشید! 💪")


def winner_announcement(rank: int, name: str, score: int, prize: dict) -> str:
    prize=dict(prize or {}); lines=[]
    if prize.get("xp"): lines.append(f"✨ {_fa_digits(prize['xp'])} XP به حساب شما اضافه شد.")
    if prize.get("vip_days"): lines.append(f"👑 {_fa_digits(prize['vip_days'])} روز VIP برای شما فعال شد.")
    if prize.get("cash_toman"): lines.append(f"🧧 پاکت {int(prize['cash_toman']):,} تومان ثبت شد و در انتظار تسویهٔ سوپرادمین است.")
    return (f"🏆 *تبریک! شما در چالش فضول‌گیر برتر رتبهٔ {_fa_digits(rank)} را کسب کردید!*\n\n"
            f"🎯 امتیاز نهایی: *{_fa_digits(score)} فضول جدید*\n"+"\n".join(lines)+
            "\n\n💛 از رقابت جذابت ممنونیم؛ منتظر رویدادهای بعدی باش!")


def results_announcement(winners: list[dict]) -> str:
    lines=[]
    for item in winners:
        rank=int(item.get("rank",0) or 0)
        if rank not in (1,2,3): continue
        icon=("🥇","🥈","🥉")[rank-1]
        name=str(item.get("name") or "بی‌نام")
        score=int(item.get("score",0) or 0)
        prize=item.get("prize") or {}
        lines.append(f"{icon} *{name}* — {_fa_digits(score)} فضول")
        bits=[]
        if prize.get("xp"): bits.append(f"✨ {_fa_digits(prize['xp'])} XP")
        if prize.get("vip_days"): bits.append(f"👑 {_fa_digits(prize['vip_days'])} روز VIP")
        if prize.get("cash_toman"):
            cash=f"{int(prize['cash_toman']):,}".replace(",","٬")
            bits.append(f"🧧 پاکت {cash} تومان (در انتظار تسویهٔ دستی)")
        lines.extend("   • "+bit for bit in bits) if bits else lines.append("   • بدون جایزهٔ تنظیم‌شده")
    if not lines:
        return ("🏁 *چالش فضول‌گیر برتر به پایان رسید*\n\n"
                "این دوره امتیاز واجد شرایطی ثبت نشد؛ جایزه‌ای تسویه نگردید.\n"
                "💛 از همراهی شما ممنونیم؛ برای رقابت بعدی آماده باشید!")
    return ("🏁 *نتایج نهایی چالش فضول‌گیر برتر* 🏆\n\n"+"\n".join(lines)+
            "\n\n🎉 به همهٔ برندگان تبریک می‌گوییم و از تمام کارآگاهان شرکت‌کننده ممنونیم!")


def record_run(challenge_id: str, status: str, cfg: dict) -> None:
    ensure_schema()
    db.execute("INSERT OR REPLACE INTO challenge_runs(challenge_id,status,config_json,created_at,result_json) VALUES(?,?,?,?, '{}')",
               (challenge_id, status, json.dumps(cfg, ensure_ascii=False), iso()))


def status_changed(challenge_id: str, status: str) -> None:
    ensure_schema()
    now_s = iso()
    if status == "active":
        db.execute("UPDATE challenge_runs SET status=?,started_at=COALESCE(started_at,?) WHERE challenge_id=?",
                   (status, now_s, challenge_id))
    elif status in ("finished", "cancelled"):
        db.execute("UPDATE challenge_runs SET status=?,ended_at=? WHERE challenge_id=?", (status, now_s, challenge_id))
    else:
        db.execute("UPDATE challenge_runs SET status=? WHERE challenge_id=?", (status, challenge_id))


def registration_open(challenge_id: str | None = None) -> bool:
    cfg=config(challenge_id)
    return bool(cfg.get("registration_open",True))


def _before_challenge_end(state: dict) -> bool:
    try:
        deadline=datetime.strptime(state.get("challenge_end_utc", ""),FMT).replace(tzinfo=timezone.utc)
        return now()<deadline
    except (ValueError,TypeError):
        return True


def claim_alert(challenge_id: str, alert_key: str) -> bool:
    """Atomically claim a once-per-run admin alert so challenge ticks don't spam."""
    ensure_schema()
    with db.tx() as c:
        cur=c.execute("INSERT OR IGNORE INTO challenge_alerts(challenge_id,alert_key,created_at) VALUES(?,?,?)",
                      (challenge_id,str(alert_key),iso()))
        return cur.rowcount==1


def _is_vip(user_id: int) -> bool:
    try:
        return vip.is_active(int(user_id))
    except Exception:
        return False


def eligible(user_id: int, challenge_id: str | None = None) -> tuple[bool, str]:
    cfg = config(challenge_id)
    mode = cfg.get("eligibility", "all")
    if mode == "vip" and not _is_vip(user_id):
        return False, "این رقابت فقط برای کاربران VIP است."
    row = db.row("SELECT joined_at,created_at FROM users WHERE user_id=?", (int(user_id),))
    if not row:
        return False, "برای شرکت در چالش ابتدا ربات را شروع کنید."
    if mode == "new" or mode == "new_users":
        stamp = row.get("joined_at") or row.get("created_at")
        try:
            dt = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TEHRAN)
            age_days = int((now() - dt.astimezone(timezone.utc)).total_seconds() // 86400)
            max_age = int(cfg.get("new_user_days", 30))
            if age_days < 0 or age_days > max_age:
                return False, f"فقط کاربران تازه‌واردِ {max_age} روز اخیر می‌توانند شرکت کنند."
        except (ValueError, TypeError):
            return False, "تاریخ عضویت شما برای بررسی شرایط در دسترس نیست."
    if mode == "custom":
        ids = {int(x) for x in cfg.get("eligible_user_ids", []) if str(x).isdigit()}
        if int(user_id) not in ids:
            return False, "شما در فهرست مجاز این چالش نیستید."
    if db.scalar("SELECT COALESCE(is_banned,0) OR COALESCE(blocked_by_admin,0) FROM users WHERE user_id=?",
                 (int(user_id),), 0):
        return False, "حساب مسدودشده امکان شرکت در چالش را ندارد."
    return True, ""


def begin_join(user_id: int, challenge_id: str | None = None) -> dict:
    from services import challenge
    ensure_schema()
    state = challenge.snapshot()
    token = challenge_id or challenge.run_id(state)
    if not token or challenge.run_id(state) != token or state.get("challenge_status") not in ("scheduled", "active"):
        raise AppError("CHALLENGE_CLOSED", "ثبت‌نام این چالش بسته شده است.", 409)
    cfg = config(token)
    if not cfg.get("registration_open",True):
        raise AppError("REGISTRATION_CLOSED", "ثبت‌نام این چالش موقتاً توسط مدیر بسته شده است.", 409)
    if state.get("challenge_status")=="active" and not _before_challenge_end(state):
        raise AppError("CHALLENGE_CLOSED", "مهلت چالش به پایان رسیده است.", 409)
    ok, reason = eligible(user_id, token)
    if not ok:
        raise AppError("NOT_ELIGIBLE", reason, 403)
    fee = int(cfg.get("entry_fee_toman", 0) or 0)
    old = db.row("SELECT status,tracking_code FROM challenge_entries WHERE challenge_id=? AND user_id=?", (token, int(user_id)))
    if old and old["status"] == "joined":
        return {"joined": True, "tracking_code": old.get("tracking_code"), "fee_toman": fee}
    if fee == 0:
        with db.tx() as c:
            c.execute("INSERT INTO challenge_entries(challenge_id,user_id,status,joined_at,fee_toman) VALUES(?,?, 'joined', ?,0) "
                      "ON CONFLICT(challenge_id,user_id) DO UPDATE SET status='joined',joined_at=excluded.joined_at,fee_toman=0,excluded=0",
                      (token, int(user_id), iso()))
        return {"joined": True, "free": True, "fee_toman": 0}
    # Recheck paid/pending state under one write lock so simultaneous double taps
    # cannot create multiple payable invoices for the same participant.
    payload=f"challenge:{token}:{int(user_id)}:{secrets.token_hex(8)}"
    with db.tx() as c:
        current=c.execute("SELECT status,tracking_code FROM challenge_entries WHERE challenge_id=? AND user_id=?",(token,int(user_id))).fetchone()
        if current and current["status"]=="joined":
            return {"joined":True,"tracking_code":current["tracking_code"],"fee_toman":fee}
        pending=c.execute("SELECT payload,amount_toman FROM challenge_payments WHERE challenge_id=? AND user_id=? AND status='pending' ORDER BY id DESC LIMIT 1",(token,int(user_id))).fetchone()
        if pending:
            return {"joined":False,"invoice_pending":True,"payload":pending["payload"],"fee_toman":pending["amount_toman"]}
        c.execute("INSERT INTO challenge_entries(challenge_id,user_id,status,fee_toman) VALUES(?,?, 'pending_payment', ?) "
                  "ON CONFLICT(challenge_id,user_id) DO UPDATE SET status='pending_payment',fee_toman=excluded.fee_toman,excluded=0",
                  (token,int(user_id),fee))
        c.execute("INSERT INTO challenge_payments(challenge_id,user_id,payload,amount_toman,status,created_at) VALUES(?,?,?,?, 'pending',?)",
                  (token,int(user_id),payload,fee,iso()))
    return {"joined":False,"invoice_pending":False,"payload":payload,"fee_toman":fee}


def fail_payment(payload: str, error: str = "") -> None:
    ensure_schema()
    row=db.row("SELECT challenge_id,user_id FROM challenge_payments WHERE payload=?",(payload,))
    if not row: return
    with db.tx() as c:
        c.execute("UPDATE challenge_payments SET status='failed',last_error=? WHERE payload=? AND status='pending'",(str(error)[:500],payload))
        c.execute("UPDATE challenge_entries SET status='not_joined' WHERE challenge_id=? AND user_id=? AND status='pending_payment'",
                  (row["challenge_id"],row["user_id"]))


def validate_checkout(payload: str, user_id: int, amount_rial: int | None) -> bool:
    ensure_schema()
    row = db.row("SELECT * FROM challenge_payments WHERE payload=?", (payload,))
    if not row or row["user_id"] != int(user_id) or row["status"] != "pending":
        return False
    from services import challenge
    state = challenge.snapshot()
    if challenge.run_id(state) != row["challenge_id"] or state.get("challenge_status") not in ("scheduled", "active"):
        return False
    ok,_=eligible(int(user_id),row["challenge_id"])
    if not ok: return False
    expected = int(row["amount_toman"]) * int(settings.TOMAN_TO_RIAL)
    return amount_rial is None or int(amount_rial) == expected


def payment_succeeded(payload: str, user_id: int, charge_id: str | None = None, amount_rial: int | None = None) -> dict | None:
    ensure_schema()
    preliminary=db.row("SELECT challenge_id FROM challenge_payments WHERE payload=? AND user_id=?",(payload,int(user_id)))
    eligible_now,eligibility_reason=eligible(int(user_id),preliminary["challenge_id"]) if preliminary else (False,"پرداخت نامعتبر است")
    with db.tx() as c:
        row = c.execute("SELECT * FROM challenge_payments WHERE payload=?", (payload,)).fetchone()
        if not row or int(row["user_id"]) != int(user_id):
            return None
        if row["status"] == "paid":
            return {"duplicate": True, "tracking_code": row["tracking_code"], "challenge_id": row["challenge_id"]}
        from services import challenge
        state = dict(c.execute("SELECT key,value FROM settings WHERE key LIKE 'challenge_%'").fetchall())
        if challenge.run_id(state) != row["challenge_id"] or state.get("challenge_status") not in ("scheduled", "active"):
            c.execute("UPDATE challenge_payments SET status='paid',charge_id=?,paid_at=?,last_error='paid after challenge closed' WHERE id=?",
                      (charge_id, iso(), row["id"]))
            # Keep a paid record but do not enroll automatically after closure; admin must follow up.
            code = f"FZ-{row['id']:06d}-{secrets.token_hex(2).upper()}"
            c.execute("UPDATE challenge_payments SET tracking_code=? WHERE id=?", (code, row["id"]))
            c.execute("UPDATE challenge_entries SET status='refund_followup',tracking_code=?,refund_status='contact_required' WHERE challenge_id=? AND user_id=?",
                      (code, row["challenge_id"], user_id))
            return {"late_payment": True, "tracking_code": code, "challenge_id": row["challenge_id"]}
        if not eligible_now:
            code=f"FZ-{row['id']:06d}-{secrets.token_hex(2).upper()}"
            c.execute("UPDATE challenge_payments SET status='paid',charge_id=?,paid_at=?,tracking_code=?,last_error=? WHERE id=?",
                      (charge_id,iso(),code,('ineligible at payment time: '+str(eligibility_reason))[:500],row["id"]))
            c.execute("UPDATE challenge_entries SET status='refund_followup',tracking_code=?,refund_status='contact_required' WHERE challenge_id=? AND user_id=?",
                      (code,row["challenge_id"],user_id))
            return {"ineligible":True,"tracking_code":code,"challenge_id":row["challenge_id"]}
        if amount_rial is not None and int(amount_rial) != int(row["amount_toman"]) * int(settings.TOMAN_TO_RIAL):
            code=f"FZ-{row['id']:06d}-{secrets.token_hex(2).upper()}"
            c.execute("UPDATE challenge_payments SET status='paid',charge_id=?,paid_at=?,tracking_code=?,last_error='successful payment amount mismatch' WHERE id=?",
                      (charge_id,iso(),code,row["id"]))
            c.execute("UPDATE challenge_entries SET status='refund_followup',tracking_code=?,refund_status='contact_required' WHERE challenge_id=? AND user_id=?",
                      (code,row["challenge_id"],user_id))
            return {"amount_mismatch": True,"tracking_code":code,"challenge_id":row["challenge_id"]}
        code = f"FZ-{row['id']:06d}-{secrets.token_hex(2).upper()}"
        c.execute("UPDATE challenge_payments SET status='paid',charge_id=?,paid_at=?,tracking_code=? WHERE id=?",
                  (charge_id, iso(), code, row["id"]))
        c.execute("UPDATE challenge_entries SET status='joined',joined_at=?,tracking_code=?,refund_status='not_applicable' WHERE challenge_id=? AND user_id=?",
                  (iso(), code, row["challenge_id"], user_id))
    return {"paid": True, "tracking_code": code, "challenge_id": row["challenge_id"], "fee_toman": row["amount_toman"]}


def register_delivery(challenge_id: str, user_id: int, kind: str, text: str) -> int:
    ensure_schema()
    with db.tx() as c:
        c.execute("INSERT OR IGNORE INTO challenge_deliveries(challenge_id,user_id,kind,text,status,created_at) VALUES(?,?,?,?,'pending',?)",
                  (challenge_id, int(user_id), kind, text, iso()))
        return int(c.execute("SELECT id FROM challenge_deliveries WHERE challenge_id=? AND user_id=? AND kind=?",
                             (challenge_id, int(user_id), kind)).fetchone()[0])


def delivery(delivery_id: int) -> dict | None:
    ensure_schema()
    return db.row("SELECT * FROM challenge_deliveries WHERE id=?", (int(delivery_id),))


def send_delivery(delivery_id: int) -> bool:
    """Send one persisted message and record a retryable result."""
    row = delivery(delivery_id)
    if not row or row["status"] == "sent":
        return bool(row and row["status"] == "sent")
    try:
        from services import bale_api
        bale_api.send_message(int(row["user_id"]), row["text"], parse_mode="Markdown")
        delivery_result(delivery_id, True)
        return True
    except Exception as exc:
        delivery_result(delivery_id, False, str(exc))
        return False


def retry_failed(challenge_id: str, user_id: int | None = None, limit: int = 500) -> dict:
    ensure_schema()
    if user_id is None:
        rows = db.rows("SELECT id FROM challenge_deliveries WHERE challenge_id=? AND status IN ('failed','pending') ORDER BY id LIMIT ?",
                       (challenge_id, max(1,min(int(limit),1000))))
    else:
        rows = db.rows("SELECT id FROM challenge_deliveries WHERE challenge_id=? AND user_id=? AND status IN ('failed','pending') ORDER BY id",
                       (challenge_id,int(user_id)))
    sent=failed=0
    for row in rows:
        if send_delivery(row["id"]): sent+=1
        else: failed+=1
    return {"attempted":len(rows),"sent":sent,"failed":failed}


def delivery_result(delivery_id: int, success: bool, error: str = "") -> None:
    ensure_schema()
    if success:
        db.execute("UPDATE challenge_deliveries SET status='sent',attempts=attempts+1,last_error='',sent_at=? WHERE id=?",
                   (iso(), int(delivery_id)))
    else:
        db.execute("UPDATE challenge_deliveries SET status='failed',attempts=attempts+1,last_error=? WHERE id=?",
                   (str(error)[:500], int(delivery_id)))


def delivery_counts(challenge_id: str) -> dict:
    ensure_schema()
    rows=db.rows("SELECT status,COUNT(*) AS total FROM challenge_deliveries WHERE challenge_id=? GROUP BY status",(challenge_id,))
    counts={"sent":0,"failed":0,"pending":0}
    counts.update({str(row["status"]):int(row["total"]) for row in rows})
    return counts


def deliveries(challenge_id: str, status: str | None = None, limit: int = 500) -> list[dict]:
    ensure_schema()
    if status:
        return db.rows("SELECT * FROM challenge_deliveries WHERE challenge_id=? AND status=? ORDER BY id DESC LIMIT ?",
                       (challenge_id, status, limit))
    return db.rows("SELECT * FROM challenge_deliveries WHERE challenge_id=? ORDER BY id DESC LIMIT ?", (challenge_id, limit))


def participant(challenge_id: str, user_id: int) -> dict | None:
    ensure_schema()
    return db.row("SELECT * FROM challenge_entries WHERE challenge_id=? AND user_id=?",(challenge_id,int(user_id)))


def joined_count(challenge_id: str) -> int:
    ensure_schema()
    return int(db.scalar("SELECT COUNT(*) FROM challenge_entries WHERE challenge_id=? AND status='joined' AND excluded=0",(challenge_id,),0) or 0)


def participants(challenge_id: str, limit: int = 500, offset: int = 0) -> dict:
    ensure_schema()
    rows = db.rows("""SELECT e.*, u.first_name,u.last_name,u.username,p.status AS payment_status,p.amount_toman,p.tracking_code AS payment_code,p.paid_at,a.rank AS award_rank,a.xp AS award_xp,a.vip_days AS award_vip_days,a.cash_toman,a.cash_status
        FROM challenge_entries e LEFT JOIN users u ON u.user_id=e.user_id
        LEFT JOIN challenge_payments p ON p.challenge_id=e.challenge_id AND p.user_id=e.user_id
          AND p.id=(SELECT MAX(p2.id) FROM challenge_payments p2 WHERE p2.challenge_id=e.challenge_id AND p2.user_id=e.user_id)
        LEFT JOIN challenge_awards a ON a.challenge_id=e.challenge_id AND a.user_id=e.user_id
        WHERE e.challenge_id=? ORDER BY e.joined_at DESC,e.user_id LIMIT ? OFFSET ?""",
        (challenge_id, max(1, min(int(limit), 1000)), max(0, int(offset))))
    total = db.scalar("SELECT COUNT(*) FROM challenge_entries WHERE challenge_id=?", (challenge_id,), 0)
    return {"items": rows, "total": int(total or 0)}


def leaderboard(challenge_id: str, limit: int = 100) -> list[dict]:
    ensure_schema()
    state = db.row("SELECT config_json FROM challenge_runs WHERE challenge_id=?", (challenge_id,)) or {}
    try:
        cfg = json.loads(state.get("config_json") or "{}")
    except ValueError:
        cfg = {}
    st = cfg.get("start_utc")
    en = cfg.get("end_utc")
    if not st or not en:
        from services import challenge
        snap = challenge.snapshot()
        st, en = snap.get("challenge_start_utc"), snap.get("challenge_end_utc")
    if not st or not en:
        return []
    rows = db.rows("""SELECT c.owner_id, u.first_name,u.last_name,u.username,
        COUNT(DISTINCT c.clicker_id) AS snoops,MIN(c.clicked_at) AS first_at,
        e.score_adjustment,e.excluded,e.status AS entry_status,e.joined_at
        FROM challenge_entries e JOIN clicks c ON c.owner_id=e.user_id
        JOIN users u ON u.user_id=e.user_id JOIN users ck ON ck.user_id=c.clicker_id
        WHERE e.challenge_id=? AND e.status='joined' AND e.excluded=0
          AND c.is_new_user=1 AND c.owner_id<>c.clicker_id
          AND c.clicked_at>=? AND c.clicked_at<? AND datetime(c.clicked_at)>=datetime(e.joined_at)
          AND NOT EXISTS (SELECT 1 FROM challenge_pauses p WHERE p.challenge_id=e.challenge_id
            AND datetime(c.clicked_at)>=datetime(p.paused_at)
            AND datetime(c.clicked_at)<datetime(COALESCE(p.resumed_at,'now')))
          AND COALESCE(u.is_banned,0)=0 AND COALESCE(u.blocked_by_admin,0)=0
          AND COALESCE(ck.is_banned,0)=0 AND COALESCE(ck.blocked_by_admin,0)=0
        GROUP BY c.owner_id ORDER BY snoops+e.score_adjustment DESC,first_at ASC LIMIT ?""",
        (challenge_id, st, en, max(1, min(int(limit), 1000))))
    out = [dict(r) for r in rows]
    # Show registered users with zero scores too, then apply audited adjustment.
    present = {int(r["owner_id"]) for r in out}
    zero = db.rows("""SELECT e.user_id AS owner_id,u.first_name,u.last_name,u.username,0 AS snoops,NULL AS first_at,
        e.score_adjustment,e.excluded,e.status AS entry_status,e.joined_at FROM challenge_entries e
        JOIN users u ON u.user_id=e.user_id WHERE e.challenge_id=? AND e.status='joined' AND e.excluded=0""", (challenge_id,))
    out.extend(dict(r) for r in zero if int(r["owner_id"]) not in present)
    for row in out:
        row["score"] = max(0, int(row.get("snoops") or 0) + int(row.get("score_adjustment") or 0))
    out.sort(key=lambda r: (-r["score"], r.get("first_at") or "9999", int(r["owner_id"])))
    return out[:max(1, min(int(limit), 1000))]


def history(limit: int = 50) -> list[dict]:
    ensure_schema()
    rows = db.rows("SELECT * FROM challenge_runs ORDER BY created_at DESC LIMIT ?", (max(1,min(int(limit),200)),))
    result = []
    for row in rows:
        d = dict(row)
        try: d["config"] = json.loads(d.pop("config_json") or "{}")
        except ValueError: d["config"] = {}
        try: d["result"] = json.loads(d.pop("result_json") or "{}")
        except ValueError: d["result"] = {}
        result.append(d)
    return result


def audit(challenge_id: str, limit: int = 200) -> list[dict]:
    ensure_schema()
    rows = db.rows("SELECT * FROM challenge_audit WHERE challenge_id=? ORDER BY id DESC LIMIT ?",
                   (challenge_id, max(1,min(int(limit),1000))))
    for r in rows:
        try: r["details"] = json.loads(r["details"] or "{}")
        except ValueError: r["details"] = {}
    return rows


def fraud_report(challenge_id: str) -> dict:
    """Signals for manual review. Duplicate visits score once; banned/blocked owners and clickers never score.

    High-volume clickers are flagged for superadmin review but are not silently excluded;
    this avoids false-positive punishment while making suspicious patterns visible.
    """
    ensure_schema(); cfg=config(challenge_id); start=cfg.get("start_utc"); end=cfg.get("end_utc")
    if not start or not end: return {"repeat_attempts":0,"blocked_clicks":0,"suspicious_clickers":[]}
    repeat=int(db.scalar("SELECT COUNT(*) FROM (SELECT owner_id,clicker_id FROM clicks WHERE clicked_at>=? AND clicked_at<? GROUP BY owner_id,clicker_id HAVING COUNT(*)>1)",(start,end),0) or 0)
    blocked=int(db.scalar("""SELECT COUNT(*) FROM clicks c LEFT JOIN users o ON o.user_id=c.owner_id LEFT JOIN users k ON k.user_id=c.clicker_id
        WHERE c.clicked_at>=? AND c.clicked_at<? AND (COALESCE(o.is_banned,0)=1 OR COALESCE(o.blocked_by_admin,0)=1 OR COALESCE(k.is_banned,0)=1 OR COALESCE(k.blocked_by_admin,0)=1)""",(start,end),0) or 0)
    burst=db.rows("""SELECT c.clicker_id,COUNT(DISTINCT c.owner_id) AS owners,MIN(c.clicked_at) AS first_at,MAX(c.clicked_at) AS last_at
        FROM clicks c WHERE c.clicked_at>=? AND c.clicked_at<? AND c.is_new_user=1
        GROUP BY c.clicker_id HAVING COUNT(DISTINCT c.owner_id)>=5 ORDER BY owners DESC LIMIT 50""",(start,end))
    return {"repeat_attempts":repeat,"blocked_clicks":blocked,"suspicious_clickers":burst}


def adjust_score(challenge_id: str, user_id: int, delta: int, reason: str, actor_id: int) -> dict:
    ensure_schema()
    reason = (reason or "").strip()
    if not reason or len(reason) > 500 or abs(int(delta)) > 1000000:
        raise AppError("VALIDATION_ERROR", "مقدار اصلاح یا دلیل معتبر نیست.", 422)
    with db.tx() as c:
        row = c.execute("SELECT score_adjustment FROM challenge_entries WHERE challenge_id=? AND user_id=?",
                        (challenge_id, int(user_id))).fetchone()
        if not row:
            raise AppError("NOT_FOUND", "شرکت‌کننده پیدا نشد.", 404)
        updated = int(row[0] or 0) + int(delta)
        c.execute("UPDATE challenge_entries SET score_adjustment=? WHERE challenge_id=? AND user_id=?",
                  (updated, challenge_id, int(user_id)))
        c.execute("INSERT INTO challenge_audit(challenge_id,actor_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?,?)",
                  (challenge_id, int(actor_id), "score_adjusted", int(user_id),
                   json.dumps({"delta": int(delta), "new_total": updated, "reason": reason}, ensure_ascii=False), iso()))
    return {"score_adjustment": updated}


def exclude_participant(challenge_id: str, user_id: int, reason: str, actor_id: int) -> None:
    ensure_schema()
    reason = (reason or "").strip()
    if not reason:
        raise AppError("VALIDATION_ERROR", "برای حذف شرکت‌کننده دلیل لازم است.", 422)
    with db.tx() as c:
        changed = c.execute("UPDATE challenge_entries SET excluded=1,excluded_reason=? WHERE challenge_id=? AND user_id=?",
                            (reason[:500], challenge_id, int(user_id))).rowcount
        if not changed:
            raise AppError("NOT_FOUND", "شرکت‌کننده پیدا نشد.", 404)
        c.execute("INSERT INTO challenge_audit(challenge_id,actor_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?,?)",
                  (challenge_id, int(actor_id), "participant_excluded", int(user_id), json.dumps({"reason": reason}, ensure_ascii=False), iso()))


def awards(challenge_id: str) -> list[dict]:
    ensure_schema()
    return db.rows("""SELECT a.*,u.first_name,u.last_name,u.username FROM challenge_awards a
        LEFT JOIN users u ON u.user_id=a.user_id WHERE a.challenge_id=? ORDER BY a.rank,a.user_id""", (challenge_id,))


def record_cash_paid(challenge_id: str, user_id: int, actor_id: int, note: str = "") -> dict:
    ensure_schema()
    with db.tx() as c:
        row = c.execute("SELECT cash_toman,cash_status FROM challenge_awards WHERE challenge_id=? AND user_id=?",
                        (challenge_id, int(user_id))).fetchone()
        if not row or int(row[0] or 0) <= 0:
            raise AppError("NOT_FOUND", "جایزهٔ نقدی این برنده پیدا نشد.", 404)
        if row[1] == "paid":
            return {"status": "paid", "already_paid": True}
        c.execute("UPDATE challenge_awards SET cash_status='paid',updated_at=? WHERE challenge_id=? AND user_id=?",
                  (iso(), challenge_id, int(user_id)))
        c.execute("INSERT INTO challenge_audit(challenge_id,actor_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?,?)",
                  (challenge_id, int(actor_id), "cash_prize_paid", int(user_id), json.dumps({"amount_toman": row[0], "note": note}, ensure_ascii=False), iso()))
    return {"status": "paid", "amount_toman": int(row[0])}


def update_run_config(challenge_id: str, cfg: dict, actor_id: int = 0) -> None:
    ensure_schema()
    row = db.row("SELECT status FROM challenge_runs WHERE challenge_id=?", (challenge_id,))
    if not row or row["status"] != "scheduled":
        raise AppError("CHALLENGE_LOCKED", "فقط چالش زمان‌بندی‌شده قابل ویرایش است.", 409)
    paid = db.scalar("SELECT COUNT(*) FROM challenge_payments WHERE challenge_id=? AND status='paid'", (challenge_id,), 0)
    if paid:
        raise AppError("PAID_ENTRIES_LOCKED", "پس از دریافت پرداخت، تغییر قوانین/هزینه/شرایط ورود مجاز نیست.", 409)
    db.execute("UPDATE challenge_runs SET config_json=? WHERE challenge_id=?",
               (json.dumps(cfg, ensure_ascii=False), challenge_id))
    _audit(challenge_id, actor_id, "challenge_edited", details={"config": cfg})


def pause_run(challenge_id: str, actor_id: int) -> dict:
    ensure_schema()
    from services import challenge
    state = challenge.snapshot()
    if challenge.run_id(state) != challenge_id or state.get("challenge_status") not in ("scheduled", "active"):
        raise AppError("CHALLENGE_STATE", "فقط چالش زمان‌بندی‌شده یا فعال قابل مکث است.", 409)
    old = state["challenge_status"]
    stamp = iso()
    with db.tx() as c:
        c.execute("INSERT INTO challenge_pauses(challenge_id,paused_at,previous_status) VALUES(?,?,?)", (challenge_id,stamp,old))
        c.execute("UPDATE settings SET value='paused' WHERE key='challenge_status'")
        c.execute("INSERT INTO settings(key,value) VALUES('challenge_paused_from',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (old,))
        c.execute("UPDATE challenge_runs SET status='paused',paused_at=?,paused_from=? WHERE challenge_id=?", (stamp,old,challenge_id))
        c.execute("INSERT INTO challenge_audit(challenge_id,actor_id,action,details,created_at) VALUES(?,?,?,?,?)",
                  (challenge_id, int(actor_id), "paused", json.dumps({"previous_status": old}), stamp))
    return {"status":"paused","previous_status":old}


def resume_run(challenge_id: str, actor_id: int) -> dict:
    ensure_schema()
    from services import challenge
    state = challenge.snapshot()
    if challenge.run_id(state) != challenge_id or state.get("challenge_status") != "paused":
        raise AppError("CHALLENGE_STATE", "چالش مکث‌شده‌ای برای ادامه وجود ندارد.", 409)
    pause = db.row("SELECT * FROM challenge_pauses WHERE challenge_id=? AND resumed_at IS NULL ORDER BY id DESC LIMIT 1", (challenge_id,))
    if not pause:
        raise AppError("CHALLENGE_STATE", "زمان مکث پیدا نشد.", 409)
    delta = max(0,int((now()-datetime.fromisoformat(pause["paused_at"].replace("Z","+00:00"))).total_seconds()))
    previous = state.get("challenge_paused_from") or "active"
    with db.tx() as c:
        c.execute("UPDATE challenge_pauses SET resumed_at=? WHERE id=?", (iso(),pause["id"]))
        for key in ("challenge_start_utc","challenge_end_utc"):
            r=c.execute("SELECT value FROM settings WHERE key=?",(key,)).fetchone()
            if r and r[0]:
                dt=datetime.strptime(r[0],FMT)+timedelta(seconds=delta)
                c.execute("UPDATE settings SET value=? WHERE key=?",(dt.strftime(FMT),key))
        c.execute("UPDATE settings SET value=? WHERE key='challenge_status'",(previous,))
        c.execute("UPDATE challenge_runs SET status=?,paused_at=NULL WHERE challenge_id=?",(previous,challenge_id))
        cfgrow=c.execute("SELECT config_json FROM challenge_runs WHERE challenge_id=?",(challenge_id,)).fetchone()
        if cfgrow:
            cfg=json.loads(cfgrow[0] or "{}")
            for key in ("start_utc","end_utc"):
                if cfg.get(key): cfg[key]=(datetime.strptime(cfg[key],FMT)+timedelta(seconds=delta)).strftime(FMT)
            c.execute("UPDATE challenge_runs SET config_json=? WHERE challenge_id=?",(json.dumps(cfg,ensure_ascii=False),challenge_id))
        c.execute("INSERT INTO challenge_audit(challenge_id,actor_id,action,details,created_at) VALUES(?,?,?,?,?)",
                  (challenge_id,int(actor_id),"resumed",json.dumps({"paused_seconds":delta}),iso()))
    return {"status":previous,"paused_seconds":delta}


def calculate_awards(challenge_id: str) -> list[tuple[int, dict]]:
    """Build rank groups from scores. Equal-score members split that rank's own prize;
    subsequent score groups keep their next rank and full configured pool.
    Integer remainders go to earlier registrations, then lower user id.
    """
    cfg=config(challenge_id)
    rewards=cfg.get("prizes",{})
    rows=[r for r in leaderboard(challenge_id,10000) if int(r.get("score",0))>0]
    rows.sort(key=lambda r:(-int(r["score"]),r.get("first_at") or "9999",r.get("joined_at") or "9999",int(r["owner_id"])))
    groups=[]
    for r in rows:
        if not groups or int(groups[-1][0]["score"])!=int(r["score"]): groups.append([r])
        else: groups[-1].append(r)
    result=[]
    for rank,group in enumerate(groups[:3],1):
        prize=rewards.get(str(rank),rewards.get(rank,{})) or {}
        assigned=[{"xp":int(prize.get("xp",0) or 0)//len(group),
                   "vip_days":int(prize.get("vip_days",0) or 0)//len(group),
                   "cash_toman":int(prize.get("cash_toman",0) or 0)//len(group)} for _ in group]
        for key in ("xp","vip_days","cash_toman"):
            remainder=int(prize.get(key,0) or 0)%len(group)
            for i in range(remainder): assigned[i][key]+=1
        for r,each in zip(group,assigned):
            result.append((rank,{**r,"award":each}))
    return result


def create_awards(challenge_id: str, rankings: list[tuple[int, dict]], reward_config: dict | None = None) -> list[dict]:
    """Apply XP/VIP atomically and persist per-winner cash settlement status.

    Equal-score members share that score band's own rank prize; subsequent score
    bands keep their configured rank prizes (the policy selected by the owner).
    """
    ensure_schema()
    paid = []
    for rank, row in rankings:
        uid=int(row["owner_id"]); score=int(row["score"])
        reward=row.get("award") or ((reward_config or {}).get(str(rank)) or (reward_config or {}).get(rank) or {})
        xp=max(0,int(reward.get("xp",0))); vd=max(0,int(reward.get("vip_days",0))); cash=max(0,int(reward.get("cash_toman",0)))
        # Same rank prize pool is divided among all tied participants by caller; amounts are already assigned.
        with db.tx() as c:
            exists=c.execute("SELECT xp_status,vip_status,cash_status,xp,vip_days,cash_toman FROM challenge_awards WHERE challenge_id=? AND user_id=?",(challenge_id,uid)).fetchone()
            if exists and exists["xp_status"]=="done" and exists["vip_status"]=="done":
                paid.append({"user_id":uid,"rank":rank,"score":score,"xp":int(exists["xp"] or 0),
                             "vip_days":int(exists["vip_days"] or 0),"cash_toman":int(exists["cash_toman"] or 0)})
                continue
            c.execute("INSERT INTO challenge_awards(challenge_id,user_id,rank,score,xp,vip_days,cash_toman,xp_status,vip_status,cash_status,updated_at) "
                      "VALUES(?,?,?,?,?,?,?,'pending','pending',?,?) ON CONFLICT(challenge_id,user_id) DO UPDATE SET rank=excluded.rank,score=excluded.score,xp=excluded.xp,vip_days=excluded.vip_days,cash_toman=excluded.cash_toman,cash_status=excluded.cash_status,updated_at=excluded.updated_at",
                      (challenge_id,uid,rank,score,xp,vd,cash,"pending" if cash else "not_applicable",iso()))
            # Atomic idempotency guard and effect for integer XP.
            cur=c.execute("UPDATE challenge_awards SET xp_status='done' WHERE challenge_id=? AND user_id=? AND xp_status='pending'",(challenge_id,uid))
            if cur.rowcount and xp:
                u=c.execute("SELECT xp,week_xp,week_key FROM users WHERE user_id=?",(uid,)).fetchone()
                if u:
                    from services.users import week_key,level_from_xp
                    wk=week_key(); new_xp=int(u[0] or 0)+xp; new_week=(int(u[1] or 0)+xp) if u[2]==wk else xp
                    c.execute("UPDATE users SET xp=?,week_xp=?,week_key=?,level_cached=? WHERE user_id=?",(new_xp,new_week,wk,level_from_xp(new_xp),uid))
            elif not xp:
                c.execute("UPDATE challenge_awards SET xp_status='done' WHERE challenge_id=? AND user_id=?",(challenge_id,uid))
            # VIP row + award state updated in the same SQLite transaction.
            if vd:
                today=now().astimezone(TEHRAN).date()
                rowvip=c.execute("SELECT expire_date FROM vip WHERE user_id=?",(uid,)).fetchone()
                try: current=datetime.strptime(rowvip[0],"%Y-%m-%d").date() if rowvip else today
                except ValueError: current=today
                base=current if current>=today else today
                exp=base+timedelta(days=vd)
                c.execute("INSERT INTO vip(user_id,expire_date) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET expire_date=excluded.expire_date",(uid,exp.isoformat()))
                c.execute("UPDATE users SET vip_until=?,vip_plan=COALESCE(vip_plan,'challenge') WHERE user_id=?",(exp.isoformat(),uid))
            c.execute("UPDATE challenge_awards SET vip_status='done',updated_at=? WHERE challenge_id=? AND user_id=?",(iso(),challenge_id,uid))
            paid.append({"user_id":uid,"rank":rank,"score":score,"xp":xp,"vip_days":vd,"cash_toman":cash})
    return paid


def save_result(challenge_id: str, result: dict) -> None:
    ensure_schema()
    db.execute("UPDATE challenge_runs SET result_json=? WHERE challenge_id=?",(json.dumps(result,ensure_ascii=False),challenge_id))


def refund_followup_targets(challenge_id: str) -> list[dict]:
    ensure_schema()
    return db.rows("SELECT DISTINCT p.user_id,p.tracking_code,p.amount_toman FROM challenge_payments p WHERE p.challenge_id=? AND p.status='paid' ORDER BY p.id",(challenge_id,))


def mark_refund_notice(challenge_id: str, user_id: int, status: str) -> None:
    ensure_schema()
    db.execute("UPDATE challenge_entries SET refund_status=? WHERE challenge_id=? AND user_id=?",(status,challenge_id,int(user_id)))
