"""ارسال مرکزی بله برای ربات و مینی‌اپ.

- پیام‌های تعاملی (high/normal) توکن‌های خودشان را دارند. پخش همگانی (bulk)
  بین درخواست‌ها فاصله می‌گذارد؛ بعد از توقف یا بیکاری توکن انباشته ندارد.
- نرخ هدف پخش بین ۲٫۵ و ۱۶ است. فقط ۴۲۹ واقعی باعث کاهش نرخ می‌شود، نه
  مسدودی توسط یک کاربر، اتمام بودجهٔ محلی، تأخیر شبکه یا تعداد گیرندگان.
- در هر پنجرهٔ محدودیت یک بار کاهش می‌دهیم. پس از retry_after ارسال از سر
  گرفته می‌شود و با تحویل‌های موفق، نرخ مرحله‌ای تا سقف تنظیم‌شده بالا می‌رود.
- ادیت و خواندن مثل دریافت آپدیت، صف ارسال پیام را متوقف نمی‌کنند. بودجهٔ
  انتظار پاسخ‌های تعاملی کوتاه است؛ انتظار پخش با دکمهٔ توقف قطع می‌شود.
"""
from __future__ import annotations

import contextlib
import logging
import math
import os
import threading
import time
from collections import deque

log = logging.getLogger("sender")

HIGH, NORMAL, BULK = "high", "normal", "bulk"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(os.environ.get(name, "") or default))
    except (TypeError, ValueError):
        return default


MAX_GATE_RATE = 2.9
BULK_RATE_MIN = 2.5
MAX_BULK_RATE = 16.0


def clamp_bulk_rate(value: float) -> float:
    """Normalize legacy saved/environment values before use or display."""
    return max(BULK_RATE_MIN, min(MAX_BULK_RATE, value)) if math.isfinite(value) else MAX_BULK_RATE


BULK_RATE_PER_SEC = clamp_bulk_rate(_env_float("SEND_BULK_RATE_PER_SEC", MAX_BULK_RATE))
# These are recovery intervals, not sleeps. Sends continue at the reduced rate.
PROBE_WAIT0 = max(1.0, _env_float("SEND_PROBE_WAIT0", 10.0))
PROBE_WAIT_CAP = max(PROBE_WAIT0, _env_float("SEND_PROBE_WAIT_CAP", 60.0))
PROBE_TRIAL = max(1.0, _env_float("SEND_PROBE_TRIAL", 5.0))
RATE_PER_SEC = max(0.5, min(MAX_GATE_RATE, _env_float("SEND_GATE_RATE_PER_SEC", 2.8)))
BURST = max(1, _env_int("SEND_GATE_BURST", 3))
EDIT_RATE_PER_SEC = max(1.0, _env_float("SEND_GATE_EDIT_RATE_PER_SEC", 4.0))
EDIT_BURST = max(1, _env_int("SEND_GATE_EDIT_BURST", 4))
PER_CHAT_SEC = max(0.0, _env_float("SEND_GATE_PER_CHAT_SEC", 1.0))            # فاصلهٔ هر چت
MAX_429_RETRIES = max(0, _env_int("SEND_429_MAX_RETRIES", 4))
DEFAULT_429_WAIT = max(0.5, _env_float("SEND_429_DEFAULT_WAIT", 3.0))
MAX_429_PAUSE = max(5.0, _env_float("SEND_429_MAX_PAUSE", 120.0))
INLINE_BUDGET = max(1.0, _env_float("SEND_INLINE_MAX_WAIT", 10.0))            # پاسخ تعاملی
# v6.0: بودجهٔ ۱۵ دقیقه‌ای برای موج 429 و retryهای درون‌گیت.
BULK_BUDGET = max(30.0, _env_float("SEND_BULK_MAX_WAIT", 900.0))              # لِین پخش
READ_BUDGET = max(1.0, _env_float("SEND_READ_MAX_WAIT", 6.0))                 # خواندنی‌ها
STATS_LOG_SEC = max(60.0, _env_float("SEND_STATS_LOG_SEC", 300.0))

# متدهایی که «پیام جدید» می‌سازند → گیت کامل (در ظرفیت تعاملی بله حساب می‌شوند)
_SEND_METHODS = {
    "sendMessage", "sendPhoto", "sendVideo", "sendAnimation", "sendAudio",
    "sendVoice", "sendVideoNote", "sendDocument", "sendSticker", "sendLocation",
    "sendVenue", "sendContact", "sendPoll", "sendDice", "sendMediaGroup",
    "sendInvoice", "copyMessage", "forwardMessage",
}
# متدهای سبک: پیام جدید نمی‌سازند (ادیت/حذف/تایپینگ) → گیت بازتر
_LIGHT_METHODS = {
    "editMessageText", "editMessageCaption", "editMessageReplyMarkup",
    "editMessageLiveLocation", "stopMessageLiveLocation", "deleteMessage",
    "sendChatAction", "setChatTitle", "pinChatMessage", "unpinChatMessage",
}


class RateLimited(Exception):
    """A Bale 429 from the HTTP client. Local timeouts use _BudgetExhausted."""

    def __init__(self, retry_after: float | None = None, description: str = ""):
        self.retry_after = retry_after
        self.description = description
        super().__init__(f"bale rate limited (retry_after={retry_after}) {description}"[:200])


class _BudgetExhausted(RateLimited):
    """بودجهٔ انتظار تمام شد — عمداً سریع شکست می‌خوریم تا نخ هندلر آزاد بماند."""


# ─── اولویت هر نخ (high برای هندلرها، bulk برای پخش همگانی) ───
_tls = threading.local()


def set_priority(level: str | None) -> None:
    _tls.priority = level


def get_priority() -> str:
    lvl = getattr(_tls, "priority", None)
    return lvl if lvl in (HIGH, NORMAL, BULK) else NORMAL


@contextlib.contextmanager
def priority(level: str):
    """`with bot_sender.priority(bot_sender.BULK): ...` — همهٔ ارسال‌های این نخ."""
    old = getattr(_tls, "priority", None)
    _tls.priority = level
    try:
        yield
    finally:
        _tls.priority = old


class SendCancelled(Exception):
    """A scoped background send is no longer relevant."""


@contextlib.contextmanager
def send_guard(check=None, *, cancel_event=None):
    """Recheck before dispatch. An optional stop event also interrupts long waits."""
    old = getattr(_tls, "send_guard", None)
    old_event = getattr(_tls, "cancel_event", None)
    _tls.send_guard = check
    _tls.cancel_event = cancel_event
    try:
        yield
    finally:
        _tls.send_guard = old
        _tls.cancel_event = old_event


def _check_send_guard():
    check = getattr(_tls, "send_guard", None)
    event = getattr(_tls, "cancel_event", None)
    if (event is not None and event.is_set()) or (check is not None and not check()):
        raise SendCancelled()


def _wait_for_retry(delay):
    event = getattr(_tls, "cancel_event", None)
    if event is None:
        time.sleep(delay)
    elif event.wait(delay):
        raise SendCancelled()


def _is_rate_limit(exc: BaseException) -> bool:
    # pyTelegramBotAPI uses .result, requests uses .response. A Response
    # with HTTP 429 is falsey, so don't test it for truthiness.
    if isinstance(exc, _BudgetExhausted):
        return False
    if isinstance(exc, RateLimited) or str(getattr(exc, "error_code", "")) == "429":
        return True
    return any(getattr(getattr(exc, attr, None), "status_code", None) == 429
               for attr in ("result", "response"))


def retry_after_seconds(*values) -> float | None:
    for value in values:
        try:
            delay = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(delay) and delay > 0:
            return delay
    return None


def _retry_after_of(exc: BaseException) -> float | None:
    data = getattr(exc, "result_json", None)
    params = data.get("parameters") if isinstance(data, dict) else None
    return retry_after_seconds(
        getattr(exc, "retry_after", None),
        params.get("retry_after") if isinstance(params, dict) else None,
        *((getattr(getattr(exc, attr, None), "headers", None) or {}).get("Retry-After")
          for attr in ("result", "response")),
    )


def _retry_delay(retry_after: float | None) -> float:
    # Never substitute a long, fixed floor pause or shorten a server deadline.
    return retry_after_seconds(retry_after) or min(DEFAULT_429_WAIT, MAX_429_PAUSE)


class _Gate:
    """Interactive token bucket plus a separate, smooth bulk dispatch clock."""

    def __init__(self, rate: float, burst: int, bulk_rate: float | None = None):
        self._base_rate = float(rate)
        self._burst = self._tokens = float(burst)
        self._ts = time.monotonic()
        self._bulk_limit = clamp_bulk_rate(BULK_RATE_PER_SEC if bulk_rate is None else bulk_rate)
        self._bulk_base = self._stable_bulk_base = self._bulk_limit
        self._last_bulk = -math.inf
        self._probe_wait = PROBE_WAIT0
        self._next_probe = 0.0
        self._probe_trial_until = 0.0
        self._probe_level = None
        self._last_429 = None
        self._pause_until = 0.0
        self._waiting = {HIGH: 0, NORMAL: 0, BULK: 0}
        self._cond = threading.Condition()

    def note_bulk_success(self) -> None:
        """Recovery needs actual successful traffic, not time spent idle/blocked."""
        with self._cond:
            now = time.monotonic()
            if now < self._pause_until:
                return
            if self._probe_level is not None:
                if now >= self._probe_trial_until:
                    self._stable_bulk_base = self._bulk_base
                    self._probe_level = None
                    self._probe_trial_until = 0.0
                    self._probe_wait = PROBE_WAIT0
                    self._next_probe = now + self._probe_wait
            elif self._bulk_base < self._bulk_limit and now >= self._next_probe:
                step = next(r for r in (4.0, 6.0, 9.0, 12.0, MAX_BULK_RATE) if r > self._bulk_base)
                self._bulk_base = self._probe_level = min(self._bulk_limit, step)
                self._probe_trial_until = now + PROBE_TRIAL
                self._cond.notify_all()

    def acquire(self, deadline: float, level: str = NORMAL, tokens: float = 1.0) -> None:
        """Reserve a dispatch slot under the lock, never hold it across HTTP."""
        cancel = getattr(_tls, "cancel_event", None)
        # Give a ready foreground request first turn, without letting a steady
        # stream of foreground traffic indefinitely starve an independent lane.
        yield_until = time.monotonic() + 1 / MAX_BULK_RATE
        with self._cond:
            self._waiting[level] += 1
            try:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise SendCancelled()
                    now = time.monotonic()
                    if now < self._pause_until:
                        ready = self._pause_until
                    elif level == BULK:
                        # No burst after a pause. Recompute on every wake so a
                        # throttle or admin change applies to all waiting workers.
                        ready = self._last_bulk + tokens / self._bulk_base
                        if self._waiting[HIGH] or self._waiting[NORMAL]:
                            ready = max(ready, yield_until)
                        if now >= ready:
                            self._last_bulk = now
                            return
                    else:
                        elapsed = max(0.0, now - self._ts)
                        self._tokens = min(self._burst, self._tokens + elapsed * self._base_rate)
                        self._ts = now
                        if (level == HIGH or not self._waiting[HIGH]) and self._tokens >= tokens:
                            self._tokens -= tokens
                            return
                        ready = now + max(0.05, (tokens - self._tokens) / self._base_rate)
                    if now >= deadline or self._pause_until > deadline:
                        raise _BudgetExhausted(ready - now, "gate budget exhausted")
                    self._cond.wait(timeout=min(ready - now, deadline - now, 1.0 if cancel else 5.0))
            finally:
                self._waiting[level] -= 1
                self._cond.notify_all()

    def note_429(self, retry_after: float | None, level: str = BULK) -> float:
        """Coalesce concurrent 429s. Honor the longest actual retry deadline."""
        with self._cond:
            now = time.monotonic()
            if now >= self._pause_until and level == BULK:
                if self._bulk_base < self._bulk_limit or self._probe_level is not None:
                    self._probe_wait = min(self._probe_wait * 2, PROBE_WAIT_CAP)
                self._bulk_base = self._stable_bulk_base = max(BULK_RATE_MIN, self._bulk_base / 2)
                self._probe_trial_until = 0.0
                self._probe_level = None
            self._last_429 = now
            self._pause_until = max(self._pause_until, now + _retry_delay(retry_after))
            self._next_probe = self._pause_until + self._probe_wait
            self._tokens = 0.0
            self._ts = now
            self._cond.notify_all()
            return self._pause_until - now

    def pause_left(self) -> float:
        with self._cond:
            return max(0.0, self._pause_until - time.monotonic())

    def snapshot(self) -> dict:
        with self._cond:
            now = time.monotonic()
            return {
                "tokens": round(self._tokens, 2), "gate_rate_per_sec": round(self._base_rate, 2),
                "bulk_rate_per_sec": round(self._bulk_base, 2),
                "bulk_limit_per_sec": round(self._bulk_limit, 2),
                "stable_bulk_rate_per_sec": round(self._stable_bulk_base, 2),
                "probe_wait": round(self._probe_wait, 1),
                "since_429": round(now - self._last_429, 1) if self._last_429 is not None else None,
                "probe_level": self._probe_level,
                "pause_left": round(max(0.0, self._pause_until - now), 1),
                "waiting": dict(self._waiting),
            }

    def set_base_rate(self, rate: float) -> float:
        value = float(rate)
        with self._cond:
            if math.isfinite(value):
                self._base_rate = max(0.5, min(MAX_GATE_RATE, value))
                self._cond.notify_all()
            return self._base_rate

    def set_bulk_rate(self, rate: float) -> float:
        with self._cond:
            self._bulk_limit = clamp_bulk_rate(float(rate))
            self._bulk_base = self._stable_bulk_base = self._bulk_limit
            self._probe_wait = PROBE_WAIT0
            self._probe_trial_until = 0.0
            self._probe_level = None
            self._cond.notify_all()
            return self._bulk_base


_gate = _Gate(RATE_PER_SEC, BURST, BULK_RATE_PER_SEC)
_light_gate = _Gate(EDIT_RATE_PER_SEC, EDIT_BURST, BULK_RATE_PER_SEC)


def set_gate_rate(rate: float) -> float:
    """تنظیم نرخ کل پیام‌سازها (پیام/ثانیه) از پنل ادمین —فوراً لحظتی اعمال می‌شود."""
    return _gate.set_base_rate(rate)


def set_bulk_rate(rate: float) -> float:
    """تنظیم سقف پخش (۲٫۵ تا ۱۶) بدون تغییر نرخ تعاملی."""
    v = _gate.set_bulk_rate(rate)
    _light_gate.set_bulk_rate(v)
    return v


def stable_bulk_rate() -> float:
    """v6.0: نرخ پایدار پس از تکمیل اعتبارسنجی probe."""
    with _gate._cond:
        return float(_gate._stable_bulk_base)


def sender_speed() -> dict:
    """One consistent snapshot for the admin panel and broadcast progress."""
    return {**_gate.snapshot(), "max_gate_rate": MAX_GATE_RATE,
            "min_bulk_rate": BULK_RATE_MIN, "max_bulk_rate": MAX_BULK_RATE}


class _ChatPacer:
    """حداقل فاصلهٔ بین دو «ارسال پیام جدید» به یک چت — ضد اسپم یک کاربر."""

    def __init__(self, min_interval: float):
        self._min = float(min_interval)
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}

    def wait(self, chat_id, deadline: float | None = None) -> None:
        if not self._min or chat_id is None:
            return
        key = str(chat_id)
        while True:
            with self._lock:
                now = time.monotonic()
                last = self._last.get(key, 0.0)
                if now - last >= self._min:
                    self._last[key] = now
                    if len(self._last) > 8192:  # هرس گاه‌به‌گاه (حافظهٔ سالم)
                        # Keeping an hour of stale IDs forced a full scan on every send after 8192.
                        cutoff = now - self._min
                        self._last = {k: v for k, v in self._last.items() if v > cutoff}
                    return
                need = self._min - (now - last)
            if deadline is not None and time.monotonic() + need > deadline:
                raise _BudgetExhausted(need, "chat pacer")
            _wait_for_retry(min(need, 1.0))


_chat_pacer = _ChatPacer(PER_CHAT_SEC)


def _chat_of(params: dict | None):
    """chat_id را از پارامترهای درخواست برمی‌دارد (int/str هر دو ممکن‌اند)."""
    if not isinstance(params, dict):
        return None
    v = params.get("chat_id")
    if v is None:
        return None
    if isinstance(v, (int, str)):
        s = str(v).strip()
        if s:
            return s
    return None


# ─── آمار ───
class _Stats:
    def __init__(self):
        self._lock = threading.Lock()
        self.sent = 0
        self.edits = 0
        self.hits_429 = 0
        self.errors = 0
        self.fast_fails = 0
        self.wait_total = 0.0
        self.wait_max = 0.0
        self.last_pause = 0.0
        self.send_ts: deque = deque()  # مهر زمانی ارسال‌های موفق (پنجرهٔ ۶۰ثانیه)

    def note_wait(self, waited: float) -> None:
        with self._lock:
            self.wait_total += waited
            if waited > self.wait_max:
                self.wait_max = waited

    def note_ok(self, is_send: bool) -> None:
        with self._lock:
            if is_send:
                self.sent += 1
                self.send_ts.append(time.monotonic())
            else:
                self.edits += 1

    def note_429(self, pause: float = 0.0) -> None:
        with self._lock:
            self.hits_429 += 1
            if pause:
                self.last_pause = pause

    def note_error(self) -> None:
        with self._lock:
            self.errors += 1

    def note_fast_fail(self) -> None:
        with self._lock:
            self.fast_fails += 1

    def snapshot(self) -> dict:
        with self._lock:
            now = time.monotonic()
            while self.send_ts and self.send_ts[0] < now - 60.0:
                self.send_ts.popleft()
            total = max(1, self.sent + self.edits)
            return {
                "sent": self.sent, "edits": self.edits, "429": self.hits_429,
                "errors": self.errors, "fast_fails": self.fast_fails,
                "wait_avg": self.wait_total / total, "wait_max": self.wait_max,
                "rate60": len(self.send_ts), "last_pause": self.last_pause,
            }


_stats = _Stats()


def stats_text() -> str:
    """خلاصهٔ آمار sender — برای /usage ادمین."""
    s = _stats.snapshot()
    g = _gate.snapshot()
    since = "—" if g["since_429"] is None else f"{g['since_429']:.0f}s"
    return (
        f"📨 ارسال: {s['sent']} | ادیت: {s['edits']} | 429: {s['429']} | خطا: {s['errors']}"
        f" | رد سریع: {s['fast_fails']}\n"
        f"⏱️ انتظار گیت: میانگین {s['wait_avg']:.2f}s | بیشینه {s['wait_max']:.2f}s | "
        f"نرخ ۶۰ثانیهٔ اخیر: {s['rate60']} پیام/دقیقه\n"
        f"🚦 گیت تعاملی: {g['gate_rate_per_sec']:.1f}/s | bulk: {g['bulk_rate_per_sec']:.1f}/s "
        f"(پایدار {g['stable_bulk_rate_per_sec']:.1f}/s، probe={g['probe_level']}, "
        f"wait={g['probe_wait']:.0f}s، از 429={since}) | توقف "
        f"{g['pause_left']:.1f}s | صف: {g['waiting']}"
    )


def _stats_logger() -> None:
    while True:
        time.sleep(STATS_LOG_SEC)
        s = _stats.snapshot()
        if s["sent"] or s["edits"] or s["429"]:
            g = _gate.snapshot()
            log.info(
                "[sender] sent=%d edits=%d 429=%d errors=%d fast_fail=%d wait_avg=%.2fs "
                "wait_max=%.2fs rate60=%d/min gate=%.1f/s bulk=%.1f/s probe_wait=%.1f pause=%.1fs queue=%s",
                s["sent"], s["edits"], s["429"], s["errors"], s["fast_fails"],
                s["wait_avg"], s["wait_max"], s["rate60"], g["gate_rate_per_sec"],
                g["bulk_rate_per_sec"], g["probe_wait"], g["pause_left"], g["waiting"],
            )


threading.Thread(target=_stats_logger, daemon=True, name="sender-stats").start()


def normalize_method(method) -> str:
    """«sendMessage» از آدرس‌های هم شکل (مثل bot<token>/sendMessage) جدا می‌کند."""
    if not method:
        return ""
    return str(method).rstrip("/").split("/")[-1]


def _budget_for(level: str) -> float:
    if level == BULK:
        return BULK_BUDGET
    return INLINE_BUDGET


def gated(do_call, method, params: dict | None = None, level: str | None = None):
    """قلب ماژول — همهٔ فراخوانی‌های API بله باید از اینجا عبور کنند:

    ۱) طبقه‌بندی متد (پیام‌ساز / سبک / خواندنی) + اولویت نخ
    ۲) گرفتن توکن با اولویت (high > normal > bulk) — bulk هرگز جلوی کاربر را نمی‌گیرد
    ۳) اجرا؛ در ۴۲۹: توقف همان دستهٔ درخواست‌ها + تلاش مجدد **داخل بودجهٔ زمانی**
    ۴) خروج از بودجه = خطای سریع (نه خوابِ دقیقه‌ای در نخ هندلر)

    do_call: تابع بدون آرگومان که درخواست واقعی را می‌زند.
    level:   high | normal | bulk (پیش‌فرض: سطح نخ جاری)
    """
    m = normalize_method(method)
    is_send = m in _SEND_METHODS
    is_light = m in _LIGHT_METHODS
    lvl = level or get_priority()
    if lvl not in (HIGH, NORMAL, BULK):
        lvl = NORMAL

    # ── متدهای خواندنی: گیت نرخ ندارند (polling و پاسخ کالبک هرگز صف نمی‌شوند) ──
    if not (is_send or is_light):
        deadline = time.monotonic() + min(READ_BUDGET, MAX_429_PAUSE)
        attempt = 0
        while True:
            try:
                return do_call()
            except Exception as exc:
                if not _is_rate_limit(exc):
                    raise
                attempt += 1
                pause = _retry_delay(_retry_after_of(exc))
                _stats.note_429(pause)
                if attempt > min(2, MAX_429_RETRIES) or time.monotonic() + pause > deadline:
                    raise
                _wait_for_retry(min(pause, max(0.0, deadline - time.monotonic())))

    gate = _gate if is_send else _light_gate
    deadline = time.monotonic() + _budget_for(lvl)
    chat_key = _chat_of(params) if is_send else None
    attempt = 0
    while True:
        _check_send_guard()
        t0 = time.monotonic()
        try:
            if is_send:
                _chat_pacer.wait(chat_key, deadline)
            gate.acquire(deadline, lvl)
        except _BudgetExhausted:
            _stats.note_fast_fail()
            raise
        _stats.note_wait(time.monotonic() - t0)
        try:
            _check_send_guard()
            result = do_call()
            if lvl == BULK:
                gate.note_bulk_success()
            _stats.note_ok(is_send)
            return result
        except Exception as exc:
            if not _is_rate_limit(exc):
                _stats.note_error()
                raise
            attempt += 1
            pause = gate.note_429(_retry_after_of(exc), lvl)
            _stats.note_429(pause)
            left = deadline - time.monotonic()
            if attempt > MAX_429_RETRIES or left <= 0.5 or pause > left:
                _stats.note_fast_fail()
                log.warning(
                    "[sender] 429 روی %s — توقف %.0fs از بودجهٔ %.0fs بیشتر است؛ رد سریع (نخ آزاد می‌ماند)",
                    m, pause, _budget_for(lvl),
                )
                raise
            log.warning(
                "[sender] 429 روی %s (تلاش %d از %d) — مکث پیش از تکرار %.1fs",
                m, attempt, MAX_429_RETRIES, pause,
            )
            _wait_for_retry(min(pause, left))
