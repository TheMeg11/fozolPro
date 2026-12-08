"""bot_challenge.py — سیستم «چالش فضول‌گیر برتر» (استخراج‌شده از main.py — v4.7).

همهٔ توابع چالش: وضعیت، پنجرهٔ زمانی، جدول برترین‌ها، جایزه، تسویه و حلقه.
اشیاء ربات از طریق _bind(globals()) تزریق می‌شوند."""
from __future__ import annotations

import datetime
import hashlib
import io
import logging
import threading
import time
import uuid

import jdatetime

import bot_sender
from services import challenge

logger = logging.getLogger("bot_challenge")
# ─── اشیاء تزریق‌شده از main.py در زمان import (الگوی bind — کد منتقل‌شده دست‌نخورده) ───
_BIND_KEYS = ['bot', 'db', 'texts', 'types', 'logger', 'ADMIN_ID', 'TEHRAN_TZ', 'to_persian_digits', 'to_persian_int', 'escape_md', 'fmt_amount_toman', 'get_user_display', 'ApiTelegramException', 'sanitize_name', 'crown_name']


def _bind(ns: dict) -> None:
    """تزریق اشیاء runtime از globals() ربات (bot, db, texts, WHEEL_PRIZES, ...)."""
    for _k in _BIND_KEYS:
        if _k in ns:
            globals()[_k] = ns[_k]


# ====== v3.18: چالش فضول‌گیر برتر ======
def _challenge_now_tehran():
    return datetime.datetime.now(TEHRAN_TZ)

def get_challenge_status():
    return db.get_setting("challenge_status", "") or ""

def _broadcast_to_all_users(text, markup=None, challenge_id=None, statuses=("scheduled", "active")):
    """Bulk delivery; challenge messages stop on cancellation/replacement/phase change.

    The sender guard also runs after pacing/429 waits, immediately before the
    actual request. A request already accepted by Bale cannot be recalled.
    Non-challenge broadcasts (e.g. daily reports) remain unaffected.
    """
    def allowed():
        return challenge_id is None or challenge.is_current(challenge_id, statuses)

    sent = failed = skipped = 0
    started_at=time.monotonic()
    targets=db.get_broadcast_targets()
    total=len(targets)
    if challenge_id is not None:
        if "شروع رسمی شمارش" in str(text): delivery_kind="official-start"
        elif "نتایج نهایی چالش" in str(text): delivery_kind="final-results"
        elif "حدنصاب" in str(text) and "لغو شد" in str(text): delivery_kind="minimum-cancel"
        else: delivery_kind="registration-announcement"
    else:
        delivery_kind="broadcast-"+hashlib.sha256(str(text).encode("utf-8")).hexdigest()[:16]
    with bot_sender.priority(bot_sender.BULK), bot_sender.send_guard(allowed):
        for index,uid in enumerate(targets):
            if not allowed():
                skipped=total-index
                break
            did=None
            try:
                if challenge_id is not None:
                    from services import challenge_ops
                    did=challenge_ops.register_delivery(challenge_id,int(uid),delivery_kind,str(text))
                    delivery_row=challenge_ops.delivery(did)
                    if delivery_row and delivery_row["status"]=="sent":
                        skipped+=1
                        continue
                bot.send_message(uid, text, reply_markup=markup)
                sent += 1
                if did is not None: challenge_ops.delivery_result(did,True)
            except bot_sender.SendCancelled:
                if did is not None: challenge_ops.delivery_result(did,False,"challenge phase changed or cancelled")
                skipped+=total-index
                break
            except ApiTelegramException as e:
                failed+=1
                if did is not None: challenge_ops.delivery_result(did,False,str(e))
                if e.error_code == 403:
                    try: db.mark_user_blocked_bot(uid)
                    except Exception: pass
            except Exception as e:
                failed+=1
                if did is not None: challenge_ops.delivery_result(did,False,str(e))
    elapsed=max(0.0,time.monotonic()-started_at)
    # Never notify the admin about a broadcast stopped by cancellation or phase change.
    # Several workers may have been in flight before the state changed.
    if challenge_id is not None and ADMIN_ID and allowed():
        report=(f"📨 گزارش تحویل پیام چالش\nنوع پیام: {delivery_kind}\nشناسه: {challenge_id}\n"
                f"👥 کل: {total} | ✅ موفق: {sent} | ⚠️ ناموفق: {failed} | ⏭️ ناتمام: {skipped}\n"
                f"⏱ زمان: {elapsed:.1f} ثانیه | میانگین: {(sent+failed)/elapsed if elapsed else 0:.2f} پیام/ثانیه")
        try: bot.send_message(ADMIN_ID,report)
        except Exception: logger.exception("challenge delivery report failed for %s",challenge_id)
    return sent


def _challenge_utcnow():
    """اکنون به UTC — بدون timezone (سازگار با فرمت clicked_at دیتابیس)."""
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)

_CHAL_FMT = "%Y-%m-%d %H:%M:%S"

def _challenge_window():
    """v3.18: خواندن پنجرهٔ شمارش چالش از تنظیمات.
    خروجی: (start_utc_str, end_utc_str) یا None"""
    s = db.get_setting("challenge_start_utc", "") or ""
    e = db.get_setting("challenge_end_utc", "") or ""
    if not s or not e:
        return None
    try:
        datetime.datetime.strptime(s, _CHAL_FMT)
        datetime.datetime.strptime(e, _CHAL_FMT)
        return s, e
    except Exception:
        return None

def _challenge_utc_to_tehran_str(utc_str):
    """نمایش زمان UTC ذخیره‌شده به‌صورت تاریخ/ساعت تهران (فارسی)."""
    try:
        dt = datetime.datetime.strptime(utc_str, _CHAL_FMT)
        tehran = dt + datetime.timedelta(hours=3, minutes=30)  # ایران: UTC+3:30 ثابت
        return to_persian_digits(tehran.strftime("%Y-%m-%d ساعت %H:%M"))
    except Exception:
        return to_persian_digits(utc_str or "نامشخص")

def _challenge_remaining_str():
    """v3.18: زمان باقی‌مانده — scheduled: تا شروع شمارش | active: تا پایان چالش."""
    status = get_challenge_status()
    now_utc = _challenge_utcnow()
    target = None
    if status == "scheduled":
        s = db.get_setting("challenge_start_utc", "") or ""
        try: target = datetime.datetime.strptime(s, _CHAL_FMT)
        except Exception: return "زمان نامشخص"
    elif status == "active":
        e = db.get_setting("challenge_end_utc", "") or ""
        try: target = datetime.datetime.strptime(e, _CHAL_FMT)
        except Exception: return "زمان نامشخص"
    else:
        return "زمان نامشخص"
    total = max(0, int((target - now_utc).total_seconds()))
    h, m = total // 3600, (total % 3600) // 60
    if h > 0:
        return f"{to_persian_digits(h)} ساعت و {to_persian_digits(m)} دقیقه"
    return f"{to_persian_digits(m)} دقیقه"

def _challenge_standings_text(top=3, with_count=False):
    """نمایش رتبه‌بندی فقط برای ثبت‌نام‌شده‌های تأییدشدهٔ چالش جاری."""
    token=challenge.run_id(challenge.snapshot())
    if not token:
        return "هنوز شکاری ثبت نشده — اولین نفر باش! 🏁"
    try:
        from services import challenge_ops
        rows=_challenge_cached(("top",token,top),lambda:[r for r in challenge_ops.leaderboard(token,top*5) if int(r.get('score',0))>0][:top],ttl=_CHALLENGE_CACHE_TTL)
    except Exception as exc:
        logger.error("challenge standings error: %s",exc); rows=[]
    if not rows:
        return "هنوز هیچ شرکت‌کننده‌ای ثبت‌نام نکرده یا امتیازی نگرفته است. 🏁"
    icons=['🥇','🥈','🥉','🎖️']; lines=[]
    for i,r in enumerate(rows):
        uid=int(r['owner_id'])
        try: is_vip=db.is_vip(uid)
        except Exception: is_vip=False
        try: name=r.get('display_name') or (f"{r.get('first_name') or ''} {r.get('last_name') or ''}".strip()) or 'بی‌نام'
        except Exception: name='بی‌نام'
        lines.append((texts.CHALLENGE_STANDINGS_ROW_COUNT if with_count else texts.CHALLENGE_STANDINGS_ROW).format(
            icon=icons[i] if i<len(icons) else '•',name=crown_name(sanitize_name(name),is_vip),
            snoops=to_persian_digits(r['score'])))
    return "\n".join(lines)


# ── v3.24.3: کش کوتاه‌مدت نتایج چالش — کوئری رتبه/برترین‌ها هر بار full-scan گروهی
# روی clicks است؛ هر باز شدن منو = چند کوئری سنگین. کش ۵ ثانیه‌ای هم پاسخ‌دهی را
# سریع می‌کند هم قفل دیتابیس را آزادتر نگه می‌دارد.
# v3.24.6: TTL دو-لایه — جدول/پودیوم عمومی ۳۰ ثانیه (کم‌تغییر)، رتبه/امتیاز شخصی
# همان ۵ ثانیه (زنده‌بودن ادراک کاربر). در پیک شب فشار قفل DB نصف می‌شود.
_challenge_cache_lock = threading.Lock()
_challenge_cache = {}  # key -> (timestamp, value)
_CHALLENGE_CACHE_TTL = 5.0
_CHALLENGE_CACHE_TTL_BOARD = 30.0

def _challenge_cached(key, fn, ttl=None):
    _ttl = ttl or _CHALLENGE_CACHE_TTL
    now = time.time()
    with _challenge_cache_lock:
        hit = _challenge_cache.get(key)
        if hit and now - hit[0] < _ttl:
            return hit[1]
    val = fn()
    with _challenge_cache_lock:
        _challenge_cache[key] = (now, val)
        if len(_challenge_cache) > 500:  # پاک‌سازی منقضی‌ها
            expired = [k for k, (t, _) in _challenge_cache.items() if now - t >= _ttl]
            for k in expired:
                _challenge_cache.pop(k, None)
    return val

def _challenge_motivation_text(user_id):
    token=challenge.run_id(challenge.snapshot())
    if not token: return ""
    try:
        from services import challenge_ops
        rows=challenge_ops.leaderboard(token,5000)
        mine=next((i for i,r in enumerate(rows,1) if int(r['owner_id'])==int(user_id)),None)
        if mine and mine<=3: return texts.CHALLENGE_ON_PODIUM
        if not mine: return texts.CHALLENGE_NO_SCORE_YET
        if len(rows)>=3:
            gap=int(rows[2]['score'])-int(rows[mine-1]['score'])+1
            if gap<=3: return texts.CHALLENGE_GAP_TO_PODIUM.format(gap=to_persian_digits(gap))
    except Exception as exc: logger.error("challenge motivation error: %s",exc)
    return ""

def _challenge_start_challenge_preview(hours, prize_days, start_time="00:00", start_day=None):
    """Preview the counting window at the chosen Tehran day/time (start_day=None → tomorrow)."""
    start_s, end_s, start_teh, end_teh = challenge.window(_challenge_now_tehran(), hours, start_time,
                                                          start_day=start_day)
    return (start_s, end_s,
            to_persian_digits(start_teh.strftime("%Y-%m-%d ساعت %H:%M")),
            to_persian_digits(end_teh.strftime("%Y-%m-%d ساعت %H:%M")))


def _challenge_start_challenge(hours, prize_days, start_time="00:00", start_day=None):
    """Inline and Mini App share the exact same persistent configuration path."""
    from services import admin as admin_service
    start_time=challenge.normalize_start_time(start_time)
    preview=_challenge_start_challenge_preview(hours,prize_days,start_time,start_day=start_day)
    admin_service.challenge_start(int(hours),int(prize_days),start_time=start_time,start_day=start_day,
        prizes={"1":{"xp":0,"vip_days":int(prize_days),"cash_toman":0},"2":{"xp":0,"vip_days":max(0,int(prize_days)*60//100),"cash_toman":0},"3":{"xp":0,"vip_days":max(0,int(prize_days)*30//100),"cash_toman":0}})
    return preview

def _challenge_prize_for_rank(rank, reward_days):
    """v3.24.2: جایزهٔ هر رتبه — اول کامل، دوم ۶۰٪، سوم ۳۰٪ (گرد به پایین، حداقل ۱ روز)."""
    if rank == 1:
        return int(reward_days)
    if rank == 2:
        return max(1, int(reward_days * 60 // 100))
    if rank == 3:
        return max(1, int(reward_days * 30 // 100))
    return 0

# ── v4.6: جایزهٔ پاکت (توزیع دستی ادمین پس از پایان چالش) ──
def _challenge_reward_type() -> str:
    """نوع جایزهٔ چالش جاری — «vip» (پیش‌فرض) یا «envelope» (پاکت نقدی)."""
    return (db.get_setting("challenge_reward_type", "") or "vip").strip() or "vip"

def _challenge_envelope_for_rank(rank, amount):
    """سهم پاکت هر رتبه به تومان — اول کامل، دوم ۶۰٪، سوم ۳۰٪ (گرد به پایین)."""
    if rank == 1:
        return int(amount)
    if rank == 2:
        return int(amount * 60 // 100)
    if rank == 3:
        return int(amount * 30 // 100)
    return 0

def _challenge_money_fa(amount):
    """نمایش مبلغ با جداکنندهٔ هزارگان و ارقام فارسی — ۵۰۰٬۰۰۰."""
    return to_persian_digits(f"{int(amount):,}".replace(",", "٬"))

def _challenge_prize_block_text():
    """v4.6: بلوک سه‌خطی «پاداش ها» برای همهٔ اعلان‌ها — vip: روز | envelope: پاکت تومانی.
    مرجع واحد نمایش جوایز؛ هر متنی که جوایز را نشان می‌دهد باید از همین استفاده کند."""
    if _challenge_reward_type() == "envelope":
        a = db.get_setting_int("challenge_reward_amount", 0)
        if a > 0:
            return (" 🥇 پاکت " + _challenge_money_fa(a) + " تومان\n"
                    " 🥈 پاکت " + _challenge_money_fa(_challenge_envelope_for_rank(2, a)) + " تومان\n"
                    " 🥉 پاکت " + _challenge_money_fa(_challenge_envelope_for_rank(3, a)) + " تومان")
        return (" 🥇 پاکت نقدی\n"
                " 🥈 پاکت نقدی\n"
                " 🥉 پاکت نقدی (مبلغ توسط ادمین تعیین می‌شود)")
    rd = db.get_setting_int("challenge_reward_days", 3)
    return (" 🥇 " + to_persian_digits(rd) + " روز VIP\n"
            " 🥈 " + to_persian_digits(_challenge_prize_for_rank(2, rd)) + " روز VIP\n"
            " 🥉 " + to_persian_digits(_challenge_prize_for_rank(3, rd)) + " روز VIP")

def _challenge_prize_dict(reward_days):
    """v3.24.2 → v4.6: دیکشنری جوایز سه رتبه برای format متن‌های ادمین/اعلان — مرجع واحد درصد ۱۰۰/۶۰/۳۰.
    prize_block = بلوک سه‌خطی آماده (vip یا پاکت)؛ first/second/third_prize = نمایش تک‌خطی هر رتبه.
    هر متن جدیدی که جوایز را نمایش می‌دهد باید از همین استفاده کند تا محاسبه همیشه یکجا باشد."""
    rd = int(reward_days)
    if _challenge_reward_type() == "envelope":
        a = db.get_setting_int("challenge_reward_amount", 0)
        if a > 0:
            first = "پاکت " + _challenge_money_fa(a) + " تومان"
            second = "پاکت " + _challenge_money_fa(_challenge_envelope_for_rank(2, a)) + " تومان"
            third = "پاکت " + _challenge_money_fa(_challenge_envelope_for_rank(3, a)) + " تومان"
        else:
            first = second = third = "پاکت نقدی"
    else:
        first = to_persian_digits(rd) + " روز VIP"
        second = to_persian_digits(_challenge_prize_for_rank(2, rd)) + " روز VIP"
        third = to_persian_digits(_challenge_prize_for_rank(3, rd)) + " روز VIP"
    return {
        "reward_days": to_persian_digits(rd),
        "second_days": to_persian_digits(_challenge_prize_for_rank(2, rd)),
        "third_days": to_persian_digits(_challenge_prize_for_rank(3, rd)),
        "first_prize": first,
        "second_prize": second,
        "third_prize": third,
        "prize_block": _challenge_prize_block_text(),
    }

def _challenge_finish_and_settle(challenge_id=None):
    """Idempotent settlement: per-winner rewards are atomic, notifications are retryable."""
    from services import challenge_ops
    state=challenge.snapshot(); token=challenge_id or challenge.run_id(state)
    if not challenge.claim_settlement(token): return ""
    cfg=challenge_ops.config(token)
    ranked=challenge_ops.calculate_awards(token)
    awards=challenge_ops.create_awards(token,ranked,cfg.get("prizes",{}))
    award_map={int(a["user_id"]):a for a in awards}
    winner_sent=winner_failed=0; result_winners=[]
    for rank,row in ranked:
        a=award_map.get(int(row["owner_id"]))
        if not a: continue
        name=sanitize_name((row.get("first_name") or "بی‌نام"))
        shown=escape_md(name) if 'escape_md' in globals() else name
        result_winners.append({"rank":rank,"name":shown,"score":row["score"],"prize":a})
        personal=challenge_ops.winner_announcement(rank,shown,row["score"],a)
        delivery_id=challenge_ops.register_delivery(token,int(row["owner_id"]),"winner-result",personal)
        if challenge_ops.send_delivery(delivery_id): winner_sent+=1
        else: winner_failed+=1
    if ADMIN_ID:
        try:
            bot.send_message(ADMIN_ID,(f"🏅 گزارش پیام برندگان چالش {token}\n"
                f"✅ تحویل‌شده: {winner_sent} | ⚠️ ناموفق: {winner_failed} | کل برنده‌ها: {winner_sent+winner_failed}"))
        except Exception: logger.exception("winner delivery summary failed for %s",token)
    announce=challenge_ops.results_announcement(result_winners)
    challenge_ops.save_result(token,{"winners":[{"rank":r,"user_id":int(row["owner_id"]),"score":row["score"],**award_map.get(int(row["owner_id"]),{})} for r,row in ranked],"finished_at":_challenge_utcnow().isoformat()})
    _broadcast_to_all_users(announce,challenge_id=token,statuses=("active",))
    challenge.transition(token,"active","finished")
    return announce

def _challenge_registration_markup():
    try:
        from services import challenge_ops
        token=challenge.run_id(challenge.snapshot())
        is_open=challenge_ops.registration_open(token) if token else True
        m=types.InlineKeyboardMarkup(row_width=1)
        target="challenge_join" if is_open else "challenge_info"
        label="📝 مشاهدهٔ شرایط و ثبت‌نام در چالش" if is_open else "🏆 مشاهدهٔ وضعیت چالش"
        m.add(types.InlineKeyboardButton(label,callback_data=target,style="primary"))
        return m
    except Exception: return None


def _challenge_announce_worker(token: str, text: str, claim_id: str | None = None) -> None:
    stop_heartbeat=threading.Event()
    def keep_lease_alive():
        while not stop_heartbeat.wait(30):
            if not challenge.renew_announcement(token,claim_id): return
    heartbeat=None
    if claim_id:
        heartbeat=threading.Thread(target=keep_lease_alive,name=f"challenge-announce-lease-{token[:8]}",daemon=True)
        heartbeat.start()
    try:
        _broadcast_to_all_users(text,_challenge_registration_markup(),challenge_id=token,statuses=("scheduled",))
    finally:
        stop_heartbeat.set()
        challenge.complete_announcement(token,claim_id)


def _challenge_tick():
    """Recoverable lifecycle tick; announcement and settlement use expiring leases."""
    state=challenge.snapshot(); token=challenge.run_id(state)
    status=state.get("challenge_status",""); now_s=_challenge_utcnow().strftime(_CHAL_FMT)
    if token and status in ("scheduled","active"):
        try:
            from services import admin as challenge_admin
            challenge_admin.challenge_alerts(token,state)
        except Exception:
            logger.exception("challenge admin alert check failed")
    announcement_claim=uuid.uuid4().hex
    if (status in ("scheduled","active") and state.get("challenge_announce_pending")=="1"
            and challenge.claim_announcement(token,claim_id=announcement_claim)):
        from services import challenge_ops
        cfg=challenge_ops.config(token)
        custom=(state.get("challenge_announce_text","") or "").strip()
        if custom:
            custom=challenge_ops.render_announcement(custom,token,cfg,state.get("challenge_start_utc"),state.get("challenge_end_utc"))
        else:
            prizes=cfg.get("prizes",{}); prize_lines=[]
            labels={1:"🥇",2:"🥈",3:"🥉"}
            rank_names={1:"رتبهٔ اول",2:"رتبهٔ دوم",3:"رتبهٔ سوم"}
            for rank in (1,2,3):
                p=prizes.get(str(rank),{}); bits=[]
                if p.get("xp"): bits.append(f"✨ {to_persian_digits(p['xp'])} XP")
                if p.get("vip_days"): bits.append(f"👑 {to_persian_digits(p['vip_days'])} روز VIP")
                if p.get("cash_toman"): bits.append(f"🧧 پاکت {_challenge_money_fa(p['cash_toman'])} تومان")
                if bits:
                    prize_lines.append(f"{labels[rank]} *{rank_names[rank]}:*")
                    prize_lines.extend("  "+bit for bit in bits)
            prize_text="\n".join(prize_lines) if prize_lines else "هنوز جایزه‌ای تنظیم نشده"
            fee=int(cfg.get("entry_fee_toman",0) or 0)
            fee_text="رایگان" if fee==0 else f"{to_persian_digits(fee)} تومان — ثبت‌نام پس از پرداخت قطعی می‌شود"
            minimum=int(cfg.get("min_participants",0) or 0)
            minimum_text=f"حداقل {to_persian_digits(minimum)} ثبت‌نام قطعی؛ در غیر این‌صورت چالش لغو می‌شود" if minimum else "بدون حداقل ثبت‌نام"
            custom=("🏆 *چالش فضول‌گیر برتر شروع می‌شود!* 🕵️\n\n"
                f"⏳ مدت رقابت: *{to_persian_digits(cfg.get('hours',24))} ساعت*\n"
                f"🕛 زمان آغاز: *{_challenge_utc_to_tehran_str(state.get('challenge_start_utc',''))}* به وقت تهران\n"
                f"🎟️ هزینهٔ ورود: *{fee_text}*\n"
                f"👥 حدنصاب آغاز: *{minimum_text}*\n"
                f"🎁 جوایز:\n{prize_text}\n\n"
                "✅ برای شرکت، از منوی ربات روی دکمهٔ «🏆 فضول‌گیر برتر» بزن و ثبت‌نامت را تکمیل کن.\n"
                "📌 فقط کلیک‌های واجد شرایطِ پس از ثبت‌نام در امتیازت حساب می‌شوند.\n"
                "🔥 تله‌ات را آماده کن؛ رقابت نزدیک است!")
        threading.Thread(target=_challenge_announce_worker,args=(token,custom,announcement_claim),daemon=True).start()
    if status=="scheduled":
        start=state.get("challenge_start_utc","")
        if start and now_s>=start:
            from services import challenge_ops
            cfg=challenge_ops.config(token); minimum=int(cfg.get("min_participants",0) or 0)
            shortfall=challenge.cancel_if_below_minimum(token,minimum) if minimum>0 else None
            if shortfall:
                from services import admin as challenge_admin
                challenge_admin.challenge_auto_cancel_minimum(token,shortfall["participants"],shortfall["minimum"])
                return
        if start and now_s>=start and challenge.transition(token,"scheduled","active"):
            from services import challenge_ops
            announce=challenge_ops.start_announcement(int(state.get("challenge_hours",24)))
            threading.Thread(target=_broadcast_to_all_users,args=(announce,_challenge_registration_markup()),
                kwargs={"challenge_id":token,"statuses":("active",)},daemon=True).start()
            logger.info("challenge counting started")
    elif status=="active":
        end=state.get("challenge_end_utc","")
        if end and now_s>=end: _challenge_finish_and_settle(token)


def challenge_loop():
    """حلقهٔ چالش — هر ۶۰ ثانیه یک پالس.
    v5.0.2: بریکر خطا — استثناهای پیاپی به‌جای چرخش با فاصلهٔ ثابتِ ۶۰ ثانیه
    (که تا ابد لاگ‌اسپام می‌ساخت)، backoff خطی تا سقف ۱۵ دقیقه می‌گیرند.
    اولین تیک موفق، فاصله را به حالت عادی برمی‌گرداند."""
    _consecutive_errors = 0
    while True:
        try:
            _challenge_tick()
            _consecutive_errors = 0
            time.sleep(60)
        except Exception as e:
            _consecutive_errors += 1
            logger.error(f"challenge loop error: {e}")
            time.sleep(min(60 * _consecutive_errors, 900))



__all__ = ['_challenge_now_tehran', 'get_challenge_status', '_broadcast_to_all_users', '_challenge_utcnow', '_CHAL_FMT', '_challenge_window', '_challenge_utc_to_tehran_str', '_challenge_remaining_str', '_challenge_standings_text', '_challenge_cache_lock', '_challenge_cache', '_CHALLENGE_CACHE_TTL', '_CHALLENGE_CACHE_TTL_BOARD', '_challenge_cached', '_challenge_motivation_text', '_challenge_start_challenge_preview', '_challenge_start_challenge', '_challenge_prize_for_rank', '_challenge_reward_type', '_challenge_envelope_for_rank', '_challenge_money_fa', '_challenge_prize_block_text', '_challenge_prize_dict', '_challenge_finish_and_settle', '_challenge_tick', 'challenge_loop']
