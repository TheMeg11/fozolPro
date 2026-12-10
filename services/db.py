"""دسترسی به SQLite — مشترک بین ترد ربات و API.

- هر ترد اتصال خودش را دارد (thread-local)؛ اتصال‌ها autocommit هستند.
- نوشتن‌ها از طریق tx() با قفل سراسری + BEGIN IMMEDIATE سریال می‌شوند (جلوگیری از database is locked).
- WAL + busy_timeout برای خواندن هم‌زمان.
- مهاجرت فقط افزایشی: CREATE TABLE IF NOT EXISTS و ALTER TABLE ADD COLUMN پس از چک وجود ستون.
"""
from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterator

import settings

log = logging.getLogger("db")
_local = threading.local()
_write_lock = threading.RLock()
# v5.3: (ترد، کانکشن) — ترد‌های پول anyio بعد از ~۱۰ ثانیه بیکاری می‌میرند و ترد تازه کانکشن
# تازه باز می‌کند؛ قبلاً کانکشن ترد‌های مرده هرگز بسته نمی‌شد (نشت حافظه + file descriptor).
_all_conns: list[tuple[threading.Thread, sqlite3.Connection]] = []
_all_lock = threading.Lock()
_generation = 0  # v4.6.2: با هر close_all زیاد می‌شود تا کانکشن‌های thread-local باطل شوند (بعد از /restore)

# ----------------------------------------------------------------------------
# v5.0.1: تعیین امن مسیر دیتابیس — رفع crash-loop «unable to open database file»
# روی Railway اگر DB_PATH به «پوشه» (مثلاً /data) اشاره کند یا Volume قابل‌نوشتن
# نباشد، قبلاً استارتاپ با کرش‌لوپ متوقف می‌شد. حالا مسیر یک‌بار نرمال/پروب می‌شود:
#  - DB_PATH=/data یا /data/ → خودکار به /data/bot_data.db اصلاح می‌شود
#  - اگر فایلِ موجود باز نشود → خطای شفاف با چک‌لیست (فال‌بک ممنوع تا داده نپرد)
#  - اگر فایلی نیست و مسیر اصلی غیرقابل‌نوشتن است → فال‌بک به مسیر قابل‌نوشتن + هشدار بلند
# ----------------------------------------------------------------------------
_resolved_path: str | None = None
_resolve_lock = threading.Lock()
_DB_FILENAME = "bot_data.db"

_RAILWAY_CHECKLIST = (
    "چک‌لیست Railway:\n"
    "  1) Variables ← DB_PATH باید مسیر کامل «فایل» باشد: /data/bot_data.db (نه /data و نه /data/)\n"
    "  2) Settings ← Volumes ← Mount Path باید /data باشد\n"
    "  3) اگر Volume را تازه وصل/تغییر داده‌اید، یک‌بار Redeploy کنید"
)


def _sanitize_path(raw: str) -> str:
    """نرمال‌سازی مسیر DB — رایج‌ترین خطای پیکربندی Railway را خودکار اصلاح می‌کند."""
    p = (raw or "").strip().strip('"').strip("'").strip()
    if not p:
        p = f"/data/{_DB_FILENAME}"
    p = os.path.expanduser(p)
    if p.endswith("/"):
        p += _DB_FILENAME
    try:
        is_dir = os.path.isdir(p)
    except OSError:
        is_dir = False
    # DB_PATH=/data (Mount Path) یا هر مسیرِ «پوشه‌مانند» → فایل دیتابیس داخل همان پوشه
    if is_dir or "." not in os.path.basename(p):
        p = os.path.join(p, _DB_FILENAME)
    return p


def _probe_path(path: str) -> str | None:
    """None = مسیر سالم و قابل استفاده؛ در غیر این صورت دلیلِ مشکل (برای لاگ/خطا)."""
    directory = os.path.dirname(path) or "."
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        return f"ساخت پوشهٔ {directory} ممکن نیست: {exc}"
    if os.path.isdir(path):
        return f"مسیر {path} یک پوشه است، نه فایل — DB_PATH باید مسیر کامل «فایل» باشد"
    try:
        c = sqlite3.connect(path, timeout=10)
        try:
            c.execute("PRAGMA journal_mode=WAL")  # همان چیزی که _open واقعاً لازم دارد
        finally:
            c.close()
    except sqlite3.Error as exc:
        return f"sqlite نمی‌تواند {path} را باز کند: {exc}"
    return None


def _is_mountpoint(directory: str) -> bool:
    """آیا این پوشه نقطهٔ اتصال Volume است؟ (تشخیصی، از /proc/mounts)"""
    try:
        with open("/proc/mounts", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) > 1 and parts[1].replace("\\040", " ") == directory:
                    return True
    except OSError:
        pass
    return False


def _resolve() -> str:
    """مسیر نهایی DB را فقط یک‌بار تعیین و همه‌جا هم‌سو می‌کند (thread-safe).

    main.py مسیر را مستقیم از os.environ می‌خواند؛ بنابراین تصمیم نهایی علاوه بر
    settings.DB_PATH در env هم نوشته می‌شود تا هر دو مسیر (ربات و مینی‌اپ) یکی بمانند.
    """
    global _resolved_path
    if _resolved_path:
        return _resolved_path
    with _resolve_lock:
        if _resolved_path:
            return _resolved_path
        target = _sanitize_path(settings.DB_PATH)
        reason = _probe_path(target)
        if reason is None:
            _resolved_path = target
        elif os.path.exists(target) and not os.path.isdir(target):
            # فایلِ دیتابیسِ موجود باز نمی‌شود — فال‌بک یعنی رهاکردن داده‌های واقعی کاربران؛ ممنوع.
            raise RuntimeError(
                f"دیتابیس در {target} موجود است ولی باز نمی‌شود:\n  {reason}\n"
                f"{_RAILWAY_CHECKLIST}\n"
                "تا رفع این مشکل ربات عمداً بالا نمی‌آید تا داده‌ها از دست نرود."
            )
        else:
            log.error("db: مسیر اصلی قابل استفاده نیست → %s", reason)
            candidates = (
                os.path.join(str(settings.BASE_DIR), "data", _DB_FILENAME),
                os.path.join("/tmp", "fozol-data", _DB_FILENAME),
            )
            for fb in candidates:
                why = _probe_path(fb)
                if why is None:
                    log.error(
                        "db: FALLBACK — دیتابیس به %s منتقل شد (ذخیره‌سازی موقت؛ با Redeploy از بین می‌رود!).",
                        fb,
                    )
                    log.error("db: %s", _RAILWAY_CHECKLIST.replace("\n", " | "))
                    _resolved_path = fb
                    try:  # کش آواتار هم کنار دیتابیس بیفتد تا هر درخواست خطا نخورد
                        settings.AVATAR_DIR = Path(os.path.dirname(fb)) / "avatars"
                    except Exception:
                        pass
                    break
                log.error("db: مسیر جایگزین %s هم ممکن نیست → %s", fb, why)
            if not _resolved_path:
                raise RuntimeError(
                    f"هیچ مسیر قابل‌نوشتنی برای دیتابیس پیدا نشد (اصلی: {target} → {reason}).\n{_RAILWAY_CHECKLIST}"
                )
        # هم‌سویی مصرف‌کننده‌ها: services/* از settings.DB_PATH و main.py مستقیم از os.environ می‌خواند
        settings.DB_PATH = _resolved_path
        os.environ["DB_PATH"] = _resolved_path
        directory = os.path.dirname(_resolved_path) or "."
        on_volume = _is_mountpoint(directory)
        log.info(
            "db: path=%s | dir=%s | volume=%s | exists=%s",
            _resolved_path, directory, on_volume, os.path.exists(_resolved_path),
        )
        if not on_volume:
            log.warning(
                "db: مسیر دیتابیس روی فایل‌سیستم کانتینر است، نه Volume — با هر Redeploy داده‌ها پاک می‌شود! "
                "(در Railway: Volumes ← Mount Path=/data و DB_PATH=/data/bot_data.db)"
            )
        return _resolved_path


def _open(path: str) -> sqlite3.Connection:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # v5.3: کش صفحه کوچک برای هر کانکشن thread-local (۲MB) و بدون mmap — با چند ترد
    # همزمان، کش‌های بزرگ RSS را روی پلن ۵۱۲MB بی‌دلیل بالا می‌برد.
    conn.execute("PRAGMA cache_size=-2000")
    conn.execute("PRAGMA mmap_size=0")
    me = threading.current_thread()
    with _all_lock:
        _prune_dead_locked()
        _all_conns.append((me, conn))
    return conn


def _prune_dead_locked() -> None:
    """کانکشن ترد‌های مرده را می‌بندد (باید با _all_lock صدا زده شود)."""
    alive = []
    for th, c in _all_conns:
        if th.is_alive():
            alive.append((th, c))
        else:
            with contextlib.suppress(Exception):
                c.close()
    _all_conns[:] = alive


def prune_dead_connections() -> int:
    """برای حلقهٔ نگهداری/memguard — تعداد کانکشن‌های باقی‌مانده را برمی‌گرداند."""
    with _all_lock:
        _prune_dead_locked()
        return len(_all_conns)


def conn() -> sqlite3.Connection:
    path = _resolved_path or _resolve()
    c = getattr(_local, "conn", None)
    # v4.6.2: چک _generation — اگر close_all() (مثلاً بعد از /restore) اجرا شده باشد،
    # کانکشن‌های thread-localِ بقیهٔ ترد‌ها به فایل قدیمی/بسته اشاره می‌کنند و باید باز شوند.
    if (c is None or getattr(_local, "gen", -1) != _generation
            or getattr(_local, "path", None) != path):
        c = _open(path)
        _local.conn, _local.path, _local.gen = c, path, _generation
    return c


@contextlib.contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    """تراکنش نوشتنی سریال‌شده + تلاش مجدد روی قفل گذرا (database is locked).

    اگر اتصال دیگری (مثلاً اتصال ربات legacy) لحظاتی قفل نوشتن را نگه دارد،
    به‌جای خطای 500 به کاربر، چند بار با فاصله تلاش می‌کنیم؛ busy_timeout خود
    SQLite هم ۳۰ ثانیه منتظر می‌ماند. ترکیب این دو، خطای قفل را در عمل حذف می‌کند."""
    with _write_lock:
        c = conn()
        for attempt in range(5):
            try:
                c.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if attempt == 4 or "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                    raise
                time.sleep(0.4 * (attempt + 1))
        try:
            yield c
            c.execute("COMMIT")
        except BaseException:
            try:
                c.execute("ROLLBACK")
            except sqlite3.Error:  # حتی اگر rollback هم خطا داد، خطای اصلی را گم نکن
                pass
            raise


def rows(sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in conn().execute(sql, params).fetchall()]


def row(sql: str, params: tuple | list = ()) -> dict[str, Any] | None:
    r = conn().execute(sql, params).fetchone()
    return dict(r) if r else None


def scalar(sql: str, params: tuple | list = (), default: Any = 0) -> Any:
    r = conn().execute(sql, params).fetchone()
    return r[0] if r and r[0] is not None else default


def execute(sql: str, params: tuple | list = ()) -> int:
    with tx() as c:
        cur = c.execute(sql, params)
        return cur.lastrowid or cur.rowcount


def column_exists(c: sqlite3.Connection, table: str, column: str) -> bool:
    return any(r[1] == column for r in c.execute(f"PRAGMA table_info({table})").fetchall())


SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        first_name TEXT, last_name TEXT, username TEXT,
        joined_at TEXT, last_seen TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS snoop_traps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_id INTEGER NOT NULL, title TEXT NOT NULL, bait TEXT DEFAULT '',
        code TEXT NOT NULL UNIQUE, is_default INTEGER DEFAULT 0, active INTEGER DEFAULT 1,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS ix_traps_owner ON snoop_traps(owner_id)",
    """CREATE TABLE IF NOT EXISTS snoop_visits (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trap_id INTEGER NOT NULL, owner_id INTEGER NOT NULL, visitor_id INTEGER NOT NULL,
        visitor_name TEXT, visitor_username TEXT, count INTEGER DEFAULT 1,
        first_at TEXT NOT NULL, last_at TEXT NOT NULL,
        UNIQUE(trap_id, visitor_id)
    )""",
    "CREATE INDEX IF NOT EXISTS ix_visits_owner ON snoop_visits(owner_id, last_at)",
    """CREATE TABLE IF NOT EXISTS snoop_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trap_id INTEGER NOT NULL, owner_id INTEGER NOT NULL, visitor_id INTEGER NOT NULL, created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS ix_events_owner ON snoop_events(owner_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_events_time ON snoop_events(created_at)",
    """CREATE TABLE IF NOT EXISTS payments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL, plan_id TEXT NOT NULL, amount INTEGER NOT NULL,
        payload TEXT NOT NULL UNIQUE, status TEXT NOT NULL DEFAULT 'pending',
        charge_id TEXT, created_at TEXT NOT NULL, paid_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS ix_payments_user ON payments(user_id, created_at)",
    """CREATE TABLE IF NOT EXISTS support_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL, sender TEXT NOT NULL, text TEXT DEFAULT '',
        media_type TEXT, file_id TEXT, read_by_admin INTEGER DEFAULT 0, created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS ix_support_user ON support_messages(user_id, id)",
    """CREATE TABLE IF NOT EXISTS support_tickets (
        user_id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'open', updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS broadcast_jobs (
        id TEXT PRIMARY KEY, target TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL,
        total INTEGER DEFAULT 0, sent INTEGER DEFAULT 0, failed INTEGER DEFAULT 0,
        created_at TEXT NOT NULL, finished_at TEXT
    )""",
    # v6.0: رسید تحویل یکتا برای هر کاربر در هر job.
    """CREATE TABLE IF NOT EXISTS broadcast_targets (
        job_id TEXT NOT NULL, user_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER DEFAULT 0,
        last_error TEXT, updated_at TEXT NOT NULL,
        PRIMARY KEY (job_id, user_id)
    )""",
    "CREATE INDEX IF NOT EXISTS ix_bc_targets_job ON broadcast_targets(job_id, status)",
    """CREATE TABLE IF NOT EXISTS wheel_spins (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
        prize_type TEXT NOT NULL, amount INTEGER DEFAULT 0, created_at TEXT NOT NULL
    )""",
    "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT)",
    # --- v4.0 (fozol-pro): جدول‌های هستهٔ ربات legacy — همان اسکیمای main.py؛
    # اگر ربات بعداً import شود CREATE TABLE IF NOT EXISTS آن no-op است ---
    """CREATE TABLE IF NOT EXISTS vip (
        user_id INTEGER PRIMARY KEY,
        expire_date TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS traps (
        trap_code TEXT PRIMARY KEY,
        owner_id INTEGER NOT NULL,
        label TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS clicks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_id INTEGER NOT NULL,
        clicker_id INTEGER NOT NULL,
        clicker_name TEXT,
        clicker_username TEXT,
        clicked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_new_user INTEGER DEFAULT 0,
        trap_code TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS ix_clicks_owner ON clicks(owner_id, clicked_at)",
    "CREATE INDEX IF NOT EXISTS ix_clicks_trap ON clicks(trap_code)",
    """CREATE TABLE IF NOT EXISTS nicknames (
        owner_id INTEGER NOT NULL,
        clicker_id INTEGER NOT NULL,
        nickname TEXT,
        PRIMARY KEY (owner_id, clicker_id)
    )""",
    """CREATE TABLE IF NOT EXISTS forced_channels (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        channel_id TEXT UNIQUE NOT NULL,
        channel_name TEXT,
        invite_link TEXT,
        target INTEGER DEFAULT 0,
        added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""",
    # --- v4.1 (fozol-pro): جداول ربات که سرویس‌های جدید مینی‌اپ لازم دارند؛
    # در production ربات هم همین‌ها را می‌سازد و CREATE IF NOT EXISTS جمع می‌شود ---
    """CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS anon_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sender_id INTEGER NOT NULL,
        receiver_id INTEGER NOT NULL,
        text TEXT,
        timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS idx_anon_pair ON anon_logs(sender_id, receiver_id)",
    "CREATE INDEX IF NOT EXISTS idx_anon_timestamp ON anon_logs(timestamp)",
    """CREATE TABLE IF NOT EXISTS blocked_anon (
        blocker_id INTEGER NOT NULL,
        blocked_id INTEGER NOT NULL,
        PRIMARY KEY (blocker_id, blocked_id)
    )""",
    """CREATE TABLE IF NOT EXISTS user_mask (
        user_id INTEGER PRIMARY KEY,
        emoji TEXT,
        mask_text TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        type TEXT NOT NULL,
        amount INTEGER NOT NULL,
        days INTEGER DEFAULT 0,
        timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS gift_codes (
        code TEXT PRIMARY KEY,
        days INTEGER NOT NULL,
        max_uses INTEGER NOT NULL,
        used_count INTEGER DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS gift_usage (
        code TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        used_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (code, user_id)
    )""",
    # --- v4.7: جدول‌های هستهٔ ربات که سرویس‌های ماموریت/پاداش/کانال می‌خوانند ---
    # (در production ربات هم همین‌ها را می‌سازد و CREATE IF NOT EXISTS جمع می‌شود)
    """CREATE TABLE IF NOT EXISTS muted_snoops (
        owner_id INTEGER NOT NULL,
        clicker_id INTEGER NOT NULL,
        muted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (owner_id, clicker_id)
    )""",
    """CREATE TABLE IF NOT EXISTS xp_bonuses (
        user_id INTEGER NOT NULL,
        bonus_type TEXT NOT NULL,
        awarded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (user_id, bonus_type)
    )""",
    """CREATE TABLE IF NOT EXISTS reveals (
        owner_id INTEGER NOT NULL,
        clicker_id INTEGER NOT NULL,
        revealed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (owner_id, clicker_id)
    )""",
    """CREATE TABLE IF NOT EXISTS channel_joins (
        user_id INTEGER NOT NULL,
        channel_username TEXT NOT NULL,
        joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (user_id, channel_username)
    )""",
    """CREATE TABLE IF NOT EXISTS daily_bonus (
        user_id INTEGER PRIMARY KEY,
        last_claim TEXT,
        streak INTEGER DEFAULT 0,
        total_claims INTEGER DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS idx_db_last_claim ON daily_bonus(last_claim)",
    # --- v4.4: تصمیم «حفظ آبرو / لو رفتن» بازدیدکنندهٔ تله (مشترک با ربات) ---
    """CREATE TABLE IF NOT EXISTS trap_decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        visitor_id INTEGER NOT NULL,
        owner_id INTEGER NOT NULL,
        trap_code TEXT,
        is_new INTEGER DEFAULT 0,
        repeat_count INTEGER DEFAULT 1,
        display_name TEXT,
        clicker_username TEXT,
        photo_file_id TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        deadline REAL,
        created_at TEXT NOT NULL,
        resolved_at TEXT,
        paid_amount INTEGER DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS ix_trapdec_deadline ON trap_decisions(status, deadline)",
    # --- v5.3: توکن مات دکمه‌های پیام ناشناس (به‌جای شناسهٔ عددی فرستنده در callback_data) ---
    """CREATE TABLE IF NOT EXISTS anon_refs (
        token TEXT PRIMARY KEY,
        owner_id INTEGER NOT NULL,
        target_id INTEGER NOT NULL,
        created_at TEXT
    )""",
    # --- v5.4: داشبورد — کاربران فعال هر روز (به وقت تهران) با زمان اولین فعالیت ---
    # برای «فعال امروز/دیروز/میانگین ۷ روز» و «دیروز تا همین ساعت»؛ با ری‌استارت پاک نمی‌شود.
    """CREATE TABLE IF NOT EXISTS daily_active (
        day TEXT NOT NULL, user_id INTEGER NOT NULL, ts INTEGER NOT NULL,
        PRIMARY KEY(day, user_id)
    ) WITHOUT ROWID""",
    # --- v5.4: شمارنده‌های ساعتی ماندگار (درخواست‌ها، خطاها، ری‌استارت‌ها) — bucket = 'YYYY-MM-DD HH' تهران ---
    """CREATE TABLE IF NOT EXISTS stat_counters (
        bucket TEXT NOT NULL, key TEXT NOT NULL, value INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(bucket, key)
    ) WITHOUT ROWID""",
    # --- v5.4: نمونه‌های دقیقه‌ای رم/CPU سرور (برای کمینه/میانگین/بیشینه و هزینه) ---
    """CREATE TABLE IF NOT EXISTS server_samples (
        ts INTEGER PRIMARY KEY, mem_mb REAL, cpu REAL
    ) WITHOUT ROWID""",
]

# ستون‌هایی که ممکن است در جدول users فعلی main.py نباشند (افزایشی و امن)
# v4.0 (fozol-pro): ستون‌های ربات (blocked/blocked_by_admin/level_cached/created_at/source) هم
# اینجا تضمین می‌شوند تا حالت API-only هم بدون import ربات کار کند — هم‌سکیمای main.py.
USER_COLUMNS = {
    "first_name": "TEXT", "last_name": "TEXT", "username": "TEXT",
    "joined_at": "TEXT", "last_seen": "TEXT",
    "xp": "INTEGER DEFAULT 0", "week_xp": "INTEGER DEFAULT 0", "week_key": "TEXT",
    "vip_until": "TEXT", "vip_plan": "TEXT", "is_banned": "INTEGER DEFAULT 0", "last_spin_at": "TEXT",
    "blocked": "INTEGER DEFAULT 0", "blocked_by_admin": "INTEGER DEFAULT 0",
    "level_cached": "INTEGER DEFAULT 1", "created_at": "TEXT", "source": "TEXT",
    "last_active_date": "TEXT",  # شمارندهٔ «کاربران فعال امروز» ربات
    "hide_leaderboard_week": "INTEGER DEFAULT 0",  # v4.4: مخفی‌سازی جداگانهٔ هفتگی برترین‌ها
    "active_title": "INTEGER",  # v4.4: لقب فعال انتخابی (کلید LEVEL_NAMES)
    # v4.4: ستون‌های ربات که سرویس‌های مینی‌اپ هم می‌خوانند (در حالت API-only تضمین شوند)
    "display_name": "TEXT",
    "hide_leaderboard": "INTEGER DEFAULT 0",
    "streak_count": "INTEGER DEFAULT 0",
    "last_streak_date": "TEXT",
    # v4.7: ستون‌های ربات که سرویس‌های ماموریت/پاداش/اخطار می‌خوانند
    "warning_count": "INTEGER DEFAULT 0",
    "welcome_text": "TEXT",
    "welcome_photo": "TEXT",
    "last_wheel_date": "TEXT",
    "last_giftvip_date": "TEXT",
    "trial_given": "INTEGER DEFAULT 0",
    # v5.1: وضعیت «کاربر ربات را بلاک کرده» — پخش/اعلان‌ها دوباره سراغش نروند
    "blocked_bot": "INTEGER DEFAULT 0",
    # v5.4: «حداقل یک درخواست» (ربات) — داشبورد در حالت API-only هم بخواندش
    "requested": "INTEGER DEFAULT 0",
}


def migrate() -> None:
    with tx() as c:
        for stmt in SCHEMA:
            c.execute(stmt)
        for col, decl in USER_COLUMNS.items():
            if not column_exists(c, "users", col):
                c.execute(f"ALTER TABLE users ADD COLUMN {col} {decl}")
                log.info("migration: users.%s added", col)
        # v4.3: هم‌سکما کردن forced_channels با ربات (ستون target برای هدف جذب)
        if not column_exists(c, "forced_channels", "target"):
            c.execute("ALTER TABLE forced_channels ADD COLUMN target INTEGER DEFAULT 0")
            log.info("migration: forced_channels.target added")
        c.execute("CREATE INDEX IF NOT EXISTS ix_users_xp ON users(xp)")
    log.info("database ready at %s (WAL)", settings.DB_PATH)


def kv_get(key: str, default: str | None = None) -> str | None:
    r = row("SELECT value FROM kv WHERE key=?", (key,))
    return r["value"] if r else default


def kv_set(key: str, value: str) -> None:
    execute("INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def close_all() -> None:
    global _generation
    with _all_lock:
        for _th, c in _all_conns:
            with contextlib.suppress(Exception):
                c.close()
        _all_conns.clear()
    _generation += 1  # v4.6.2: کانکشن‌های کش‌شدهٔ همهٔ ترد‌ها را باطل کن
    _local.__dict__.clear()
