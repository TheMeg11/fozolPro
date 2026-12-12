"""Private admin chat: draft → audience → preview → confirmed bulk delivery."""
from __future__ import annotations

import logging
import secrets
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace

from telebot import types

import bot_sender
import config
from bot_helpers import to_persian_digits as fa
from services import broadcast

log = logging.getLogger("bot_broadcast")
# Copy/forward by ID and text sends have no file upload. Don't tie up a handler
# or keep a stopped worker alive for the default 30s per transport attempt.
REQUEST_TIMEOUT = 8


def _is_forwarded_message(message):
    # pyTelegramBotAPI exposes forward_origin, but Bale can still send legacy
    # forward_* fields which are only retained in the original JSON.
    if getattr(message, "forward_origin", None):
        return True
    raw = getattr(message, "json", None)
    fields = ("forward_from", "forward_from_user", "forward_from_chat", "forward_date", "forward_sender_name")
    return any((raw.get(k) if isinstance(raw, dict) else getattr(message, k, None)) for k in fields)


@dataclass(frozen=True)
class Draft:
    chat_id: int
    stage: str = "message"
    message: types.Message | None = None
    target: str | None = None
    total: int = 0
    forward: str | None = None
    markup: types.InlineKeyboardMarkup | None = None
    ad_text: str | None = None
    resume: dict | None = None
    panel_id: int | None = None
    preview_id: int | None = None
    deadline: float = 0

    def payload(self):
        # Only user-defined buttons go to recipients, never the admin controls.
        if self.target not in broadcast.TARGETS or not self.message:
            raise ValueError("Incomplete broadcast draft")
        text = self.ad_text
        if self.message.content_type == "text" and self.markup and not text and self.forward != "forward":
            text = self.message.text
        return {"admin_chat": self.chat_id, "target": self.target,
                "src_chat": self.message.chat.id, "src_msg": self.message.message_id,
                "forward": self.forward or "copy", "text": text,
                "parse_mode": "Markdown" if self.ad_text else "",
                "markup": self.markup.to_dict() if self.markup else None}


@dataclass
class _Run:
    stop: threading.Event = field(default_factory=threading.Event)
    stop_action: str = field(default_factory=lambda: "broadcast_stop:" + secrets.token_hex(8))


def _button(label, action):
    return types.InlineKeyboardButton(label, callback_data=action)


def _controls(draft, preview_id):
    kb = types.InlineKeyboardMarkup(row_width=1)
    cancel = _button("❌ لغو", "broadcast_mode_cancel")
    timeout = fa(config.BROADCAST_TIMEOUT // 60)
    if draft.stage == "message":
        text = ("📢 حالت پخش همگانی فعال شد!\n\nمتن، رسانه یا پیام فورواردی را بفرستید. "
                "در مرحلهٔ بعد گیرندگان را انتخاب می‌کنید.\n"
                f"⏳ فرصت ارسال پیام: {timeout} دقیقه")
        return text, kb.add(cancel)
    if draft.stage == "ad_link":
        text = ("📣 حالت تبلیغ\nلینک تبلیغ را با http:// یا https:// بفرستید.\n"
                "قبل از ارسال به همه، نمونهٔ پیام فضول‌گیری با دکمه‌های تبلیغ را می‌بینید.")
        return text, kb.add(cancel)
    if draft.stage == "audience":
        for key, label in broadcast.TARGETS.items():
            kb.add(_button(label, "broadcast_target_" + key))
        text = ("📢 پیام پخش همگانی دریافت شد.\n\n👥 پیام به چه افرادی ارسال شود؟\n"
                "ملاک، تاریخ ثبت‌نام به وقت تهران است. هفته از شنبه و ماه از اول ماه شمسی شروع می‌شود.\n"
                "تا تأیید نهایی پیامی ارسال نمی‌شود.")
        return text, kb.add(cancel)
    if draft.stage == "resume":
        job = draft.resume
        label = broadcast.TARGETS.get(job.get("target"))
        if label:
            kb.add(_button("▶️ ادامه از محل قطع", "bc_resume_go"))
        text = (f"📢 پخش همگانی نیمه‌کاره است.\n👥 مخاطبان: {label or 'نامعتبر'}\n"
                f"✅ ارسال‌شده: {fa(job['sent'])} از {fa(job['total'])}")
        return text, kb.add(_button("🗑 لغو پخش نیمه‌کاره", "bc_resume_cancel"))

    label = broadcast.TARGETS[draft.target]
    group = f"👥 مخاطبان: {label} — {fa(draft.total)} نفر"
    change = _button("👥 تغییر مخاطبان", "broadcast_change_target")
    if draft.stage == "forward":
        text = f"{group}\n📨 این پیام فوروارد شده است. چطور ارسال شود؟"
        return text, kb.add(_button("🔁 فوروارد با ذکر منبع", "broadcast_fwd_forward"),
                            _button("📋 بدون ذکر منبع", "broadcast_fwd_copy"), change, cancel)
    if draft.stage == "buttons":
        text = (f"{group}\n\n🔘 تعریف دکمه‌های اینلاین (حداکثر ۲۰ دکمه، هر خط یک دکمه):\n"
                "🔍 تلهٔ من|bot:my_link_show\n📋 فضول‌ها|bot:snooplist_page_1\n"
                "🌐 سایت ما|https://example.com\n🏠 خانه|bot:main_menu")
        return text, kb.add(_button("🔙 بازگشت به پیش‌نمایش", "broadcast_preview"), cancel)

    lines = [group]
    if draft.ad_text:
        lines.append(f"🔗 لینک تبلیغ: {draft.message.text.strip()}")
    if draft.forward:
        lines.append("🔁 فوروارد با ذکر منبع" if draft.forward == "forward" else "📋 کپی بدون ذکر منبع")
    if preview_id:
        lines.append(f"👁 پیش‌نمایش را بررسی کنید. تا {timeout} دقیقه برای تأیید فرصت دارید.")
        kb.add(_button(f"✅ تأیید و ارسال به {label}", "broadcast_confirm"))
    else:
        lines.append("⚠️ پیش‌نمایش ارسال نشد. دوباره تلاش کنید یا پیام دیگری بفرستید.")
    kb.add(_button("👁 مشاهده پیش‌نمایش", "broadcast_preview"))
    if not draft.ad_text:
        kb.add(_button("➕ افزودن دکمه اینلاین", "broadcast_buttons"))
        if draft.markup:
            kb.add(_button("🗑 حذف دکمه‌ها", "broadcast_remove_buttons"))
        kb.add(change)
    return "\n".join(lines), kb.add(cancel)


def _deliver(bot, uid, job, markup, *, preview=False):
    """Use the same transport for a sample and the actual delivery."""
    if job.get("forward") == "forward":
        sent = bot.forward_message(uid, from_chat_id=job["src_chat"], message_id=job["src_msg"],
                                   timeout=REQUEST_TIMEOUT)
    elif job.get("text") is not None:
        return bot.send_message(uid, job["text"], reply_markup=markup, parse_mode=job["parse_mode"],
                                timeout=REQUEST_TIMEOUT)
    else:
        sent = bot.copy_message(uid, from_chat_id=job["src_chat"], message_id=job["src_msg"],
                                parse_mode="", timeout=REQUEST_TIMEOUT)
    if markup:
        try:
            bot.edit_message_reply_markup(chat_id=uid, message_id=sent.message_id, reply_markup=markup,
                                          timeout=REQUEST_TIMEOUT)
        except Exception:
            if preview:
                raise
            # The content was already delivered. Retrying it would duplicate the message.
            log.warning("Could not attach broadcast buttons for %s", uid)
    return sent


class BroadcastPanel:
    """One admin, one immutable draft or one active job. Never do I/O under the lock."""

    def __init__(self, bot, parse_buttons, build_ad, back_markup):
        self.bot = bot
        self.parse_buttons = parse_buttons
        self.build_ad = build_ad
        self.back_markup = back_markup
        self._lock = threading.Lock()
        self._draft: Draft | None = None
        self._run: _Run | None = None

    def busy(self):
        with self._lock:
            return self._run is not None or self._draft is not None

    def accepts(self, chat_id):
        with self._lock:
            d = self._draft
            return d is not None and d.chat_id == chat_id and d.stage != "resume"

    def _swap(self, old, new):
        # A late API response must not revive a cancelled or superseded draft.
        with self._lock:
            if self._draft is not old or self._run is not None:
                return False
            self._draft = new
            return True

    def _notify(self, chat_id, text):
        try:
            self.bot.send_message(chat_id, text, reply_markup=self.back_markup(), parse_mode="", timeout=REQUEST_TIMEOUT)
        except Exception:
            log.exception("Could not notify broadcast admin")

    def _answer(self, call, text=None, alert=False):
        try:
            self.bot.answer_callback_query(call.id, text, show_alert=alert)
        except Exception:
            log.debug("Could not acknowledge broadcast callback", exc_info=True)

    def _remove(self, draft):
        if draft:
            for mid in (draft.panel_id, draft.preview_id):
                if mid:
                    try:
                        self.bot.delete_message(draft.chat_id, mid, timeout=3)
                    except Exception:
                        log.debug("Could not remove old broadcast panel", exc_info=True)

    def _show(self, old, draft):
        current = replace(draft, panel_id=None, preview_id=None,
                          deadline=time.monotonic() + config.BROADCAST_TIMEOUT)
        if not self._swap(old, current):
            return
        preview_id = None
        if current.stage == "preview":
            try:
                preview_id = _deliver(self.bot, current.chat_id, current.payload(), current.markup,
                                      preview=True).message_id
            except Exception:
                log.exception("Broadcast preview failed")
        try:
            text, controls = _controls(current, preview_id)
            sent = self.bot.send_message(current.chat_id, text, reply_markup=controls, parse_mode="",
                                         timeout=REQUEST_TIMEOUT)
            ready = replace(current, panel_id=sent.message_id, preview_id=preview_id,
                            deadline=time.monotonic() + config.BROADCAST_TIMEOUT)
        except Exception:
            log.exception("Broadcast panel failed")
            if self._swap(current, None):
                self._notify(current.chat_id, "❌ نمایش مرحلهٔ پخش ناموفق بود. دوباره از پنل اقدام کنید.")
            if preview_id:
                self._remove(replace(current, preview_id=preview_id))
        else:
            if not self._swap(current, ready):
                self._remove(ready)
        self._remove(old)

    def expire(self):
        with self._lock:
            draft = self._draft
            if not draft or draft.resume or time.monotonic() < draft.deadline:
                return False
            self._draft = None
        self._notify(draft.chat_id, "⏱️ مهلت پخش همگانی تمام شد. پیامی ارسال نشد.")
        self._remove(draft)
        return True

    def receive(self, message):
        if self.expire():
            return
        with self._lock:
            draft = self._draft
        if not draft or draft.chat_id != message.chat.id or draft.resume:
            return
        chat_id = draft.chat_id
        text = (message.text or "").strip()
        try:
            if text in ("❌ لغو", "/cancel"):
                if self._swap(draft, None):
                    self._notify(chat_id, "❌ پخش لغو شد.")
                    self._remove(draft)
            elif draft.stage == "buttons":
                ok, result = self.parse_buttons(text)
                if not ok:
                    self.bot.send_message(chat_id, result + "\nدوباره تلاش کنید یا /cancel را بفرستید.")
                    return
                self._show(draft, replace(draft, stage="preview", markup=result))
            elif draft.stage == "ad_link":
                if not text.startswith(("https://", "http://")):
                    self.bot.send_message(chat_id, "❌ لینک باید با http:// یا https:// شروع شود.")
                    return
                total = broadcast.count("all")
                if not total:
                    self._notify(chat_id, "گروه گیرنده‌ای ندارد. برای لغو /cancel را بفرستید.")
                    return
                ad, markup = self.build_ad(text)
                self._show(draft, Draft(chat_id, "preview", message, target="all", total=total,
                                        markup=markup, ad_text=ad))
            else:
                # Never retain the previous message's audience, buttons or attribution.
                self._show(draft, Draft(chat_id, "audience", message))
        except Exception:
            log.exception("Broadcast input failed")
            self._notify(chat_id, "⚠️ پیام پردازش نشد. دوباره تلاش کنید یا /cancel را بفرستید.")

    def offer_resume(self, chat_id, old=None):
        state = broadcast.interrupted()
        if not state:
            return False
        self._show(old, Draft(chat_id, "resume", resume=state))
        return True

    def callback(self, call):
        data, chat_id = call.data, call.message.chat.id
        with self._lock:
            draft, run = self._draft, self._run
        if run:
            if data == run.stop_action:
                run.stop.set()
                return self._answer(call, "⏹️ درخواست توقف ثبت شد.")
            return self._answer(call, "یک پخش در حال اجراست.", True)
        if data in ("admin_broadcast", "admin_ad_mode"):
            self._answer(call)
            if not self.offer_resume(chat_id, draft):
                self._show(draft, Draft(chat_id, "ad_link" if data == "admin_ad_mode" else "message"))
            return
        if (not draft or chat_id != draft.chat_id or not draft.panel_id
                or call.message.message_id != draft.panel_id or self.expire()):
            return self._answer(call, "این دکمه منقضی شده است.", True)

        stage = draft.stage
        if stage == "resume":
            if data == "bc_resume_go" and draft.resume.get("target") in broadcast.TARGETS:
                return self._launch(call, draft)
            if data == "bc_resume_cancel" and self._swap(draft, None):
                broadcast.clear(draft.resume.get("job_id"))
                self._answer(call)
                self._notify(chat_id, "🗑 پخش نیمه‌کاره لغو شد.")
                self._remove(draft)
                return
        elif data == "broadcast_mode_cancel":
            self._answer(call, "لغو شد.")
            if self._swap(draft, None):
                self._notify(chat_id, "❌ پخش لغو شد.")
                self._remove(draft)
            return
        elif stage == "audience" and data.startswith("broadcast_target_"):
            target = data.removeprefix("broadcast_target_")
            if target not in broadcast.TARGETS:
                return self._answer(call, "گروه نامعتبر است.", True)
            total = broadcast.count(target)
            if not total:
                return self._answer(call, "این گروه گیرنده‌ای ندارد. گروه دیگری انتخاب کنید.", True)
            next_stage = "forward" if _is_forwarded_message(draft.message) else "preview"
            self._answer(call)
            return self._show(draft, replace(draft, stage=next_stage, target=target, total=total))
        elif stage == "forward" and data in ("broadcast_fwd_forward", "broadcast_fwd_copy"):
            self._answer(call)
            return self._show(draft, replace(draft, stage="preview", forward=data.removeprefix("broadcast_fwd_")))
        elif stage in ("preview", "forward") and not draft.ad_text and data == "broadcast_change_target":
            self._answer(call)
            return self._show(draft, replace(draft, stage="audience", target=None, total=0, forward=None))
        elif stage in ("preview", "buttons") and data == "broadcast_preview":
            self._answer(call)
            return self._show(draft, replace(draft, stage="preview"))
        elif stage == "preview":
            if data == "broadcast_confirm" and draft.preview_id and draft.total and draft.target in broadcast.TARGETS:
                return self._launch(call, draft)
            if not draft.ad_text and data == "broadcast_buttons":
                self._answer(call)
                return self._show(draft, replace(draft, stage="buttons"))
            if not draft.ad_text and data == "broadcast_remove_buttons":
                self._answer(call)
                return self._show(draft, replace(draft, markup=None))
        self._answer(call, "این گزینه در مرحلهٔ فعلی معتبر نیست.", True)

    def _launch(self, call, draft):
        run = _Run()
        with self._lock:
            start = self._draft is draft and self._run is None
            if start:
                self._draft, self._run = None, run
        if not start:
            return self._answer(call, "این پخش قبلاً تعیین تکلیف شده است.", True)
        try:
            threading.Thread(target=self._worker, args=(draft, run), name="bot-broadcast", daemon=True).start()
        except Exception:
            with self._lock:
                self._draft, self._run = draft, None
            raise
        self._answer(call, "🚀 شروع ارسال...")
        self._remove(draft)

    def _worker(self, draft, run):
        try:
            job = draft.resume or draft.payload()
            if not job.get("src_msg") or job.get("admin_chat") != draft.chat_id:
                raise ValueError("Invalid broadcast source")
            if "job_id" not in job:
                job = broadcast.begin(job, legacy=bool(draft.resume))
            self._send_job(job, run, bool(draft.resume))
        except Exception:
            log.exception("Broadcast interrupted")
            self._notify(draft.chat_id, "⚠️ پخش متوقف شد. برای بررسی یا ادامه، پخش همگانی را دوباره باز کنید.")
        finally:
            with self._lock:
                self._run = None

    def _send_one(self, job, markup, run, uid, eligible):
        if run.stop.is_set():
            return
        if not eligible:
            result = "excluded"
        else:
            # The shared TeleBot already goes through the gated API. Creating a
            # new threaded TeleBot per job would leak its polling worker pool.
            with bot_sender.priority(bot_sender.BULK), bot_sender.send_guard(cancel_event=run.stop):
                try:
                    _deliver(self.bot, uid, job, markup)
                    result = "ok"
                except bot_sender.SendCancelled:
                    return
                except Exception as exc:
                    # 429 and network retries are bounded by the existing sender/API.
                    result = "blocked" if getattr(exc, "error_code", None) == 403 else "failed"
                    if result == "failed":
                        log.debug("Broadcast delivery failed", exc_info=True)
        broadcast.record(job["job_id"], uid, result)
        return result

    def _send_job(self, job, run, resumed):
        chat_id, total = job["admin_chat"], job["total"]
        if total == job["done"]:
            broadcast.clear(job["job_id"])
            self._notify(chat_id, "هیچ گیرنده‌ای برای ارسال باقی نمانده است.")
            return
        markup = types.InlineKeyboardMarkup.de_json(job.get("markup"))
        stop_kb = types.InlineKeyboardMarkup().add(_button("⏹️ توقف ارسال", run.stop_action))
        counts = {"ok": job["sent"], "failed": job["failed"], "blocked": job["blocked"]}
        done = job["done"]
        started = last_update = time.monotonic()

        def report(title):
            elapsed = time.monotonic() - started
            speed = (counts["ok"] - job["sent"]) / elapsed if elapsed else 0
            return (f"{title}\n👥 {broadcast.TARGETS[job['target']]} — {fa(total)} گیرنده\n"
                    f"✅ ارسال موفق: {fa(counts['ok'])}\n🚫 مسدود: {fa(counts['blocked'])}\n"
                    f"⚠️ خطا: {fa(counts['failed'])}\n📊 پیشرفت: {fa(done * 100 // total)}٪\n"
                    f"⏱️ زمان: {fa(int(elapsed))} ثانیه | سرعت: {fa(f'{speed:.2f}')} پیام/ثانیه")

        head = "♻️ ادامهٔ پخش از محل قطع" if resumed else "📢 شروع پخش همگانی"
        progress = self.bot.send_message(chat_id, report(head), reply_markup=stop_kb, timeout=REQUEST_TIMEOUT)
        workers = config.BROADCAST_WORKERS
        recipients = broadcast.pending(job["job_id"], page_size=workers * 8)
        pending = set()
        def update_progress(text):
            try:
                self.bot.edit_message_text(text, chat_id, progress.message_id,
                                           reply_markup=stop_kb, timeout=REQUEST_TIMEOUT)
            except Exception:
                log.debug("Broadcast progress edit failed", exc_info=True)

        # Progress I/O must never stall the coordinator and drain its small queue.
        # One independent worker coalesces slow updates; it is joined before the
        # final report so an older edit cannot overwrite the final status.
        update = None
        with (ThreadPoolExecutor(max_workers=workers, thread_name_prefix="broadcast") as pool,
              ThreadPoolExecutor(max_workers=1, thread_name_prefix="broadcast-progress") as updates):
            try:
                while True:
                    while len(pending) < workers * 2 and not run.stop.is_set():
                        recipient = next(recipients, None)
                        if recipient is None:
                            break
                        pending.add(pool.submit(self._send_one, job, markup, run, *recipient))
                    if not pending:
                        break
                    finished, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
                    for future in finished:
                        result = future.result()
                        if result:
                            done += 1
                            if result in counts:
                                counts[result] += 1
                    if not run.stop.is_set() and time.monotonic() - last_update >= 5:
                        last_update = time.monotonic()
                        if update is None or update.done():
                            update = updates.submit(update_progress, report("📢 پخش در حال اجرا..."))
            except Exception:
                run.stop.set()
                raise

        success = counts["ok"] * 100 // total
        broadcast.clear(job["job_id"], stats=f"{counts['ok']}/{total} ({success}%)")
        title = "⏹️ پخش همگانی متوقف شد" if run.stop.is_set() else "✅ پخش همگانی پایان یافت"
        summary = report(title) + f"\n⏭️ ردشده: {fa(total - sum(counts.values()))} | نرخ موفقیت: {fa(success)}٪"
        try:
            self.bot.edit_message_text(summary, chat_id, progress.message_id, reply_markup=self.back_markup(),
                                       timeout=REQUEST_TIMEOUT)
        except Exception:
            log.debug("Could not replace progress with final report", exc_info=True)
            self._notify(chat_id, summary)
