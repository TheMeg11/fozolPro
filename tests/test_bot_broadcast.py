"""Chat broadcasts: the real telebot dispatcher and a temporary SQLite database, no network."""
import importlib.util
import itertools
import json
import logging
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from telebot import apihelper, types

import bot_sender
import config
from services import broadcast, db

ADMIN = 999
# Monday 00:10 in Tehran. Saturday was Dec 12, and Azar began Nov 22.
NOW = datetime(2026, 12, 13, 20, 40, tzinfo=UTC)
GROUPS = {
    "all": [1, 2, 3, 4, 5, 6, 7, 8, 9], "vip": [1, 5], "free": [2, 3, 4, 6, 7, 8, 9],
    "week": [4, 5, 6, 7], "today": [6, 7], "month": [2, 3, 4, 5, 6, 7],
}


@pytest.fixture
def users(tmp_path, monkeypatch):
    db.close_all()
    path = str(tmp_path / "broadcast.db")
    monkeypatch.setenv("DB_PATH", path)
    monkeypatch.setattr(db, "_resolved_path", path)
    monkeypatch.setattr(broadcast, "now", lambda: NOW)
    db.migrate()
    with db.tx() as c:
        c.executemany("INSERT INTO users(user_id,created_at) VALUES(?,?)", [
            (1, "2026-11-21 23:59:59"), (2, "2026-11-22 00:00:00"), (3, "2026-12-11 23:59:59"),
            (4, "2026-12-12 00:00:00"), (5, "2026-12-13 23:59:59"), (6, "2026-12-14 00:00:00"),
            (7, None), (8, None), (9, "2026-12-14 00:10:01"),
        ])
        c.execute("UPDATE users SET joined_at='2026-12-13T20:30:00+00:00' WHERE user_id=7")
        c.execute("UPDATE users SET joined_at='2026-12-13T20:35:00+00:00' WHERE user_id=1")
        c.execute("UPDATE users SET blocked=NULL, blocked_bot=NULL WHERE user_id=4")
        c.execute("UPDATE users SET vip_until='2026-12-13T20:41:00+00:00' WHERE user_id=5")
        c.execute("UPDATE users SET vip_until='2026-12-13T20:40:00+00:00' WHERE user_id=6")
        for uid, col in enumerate(("blocked", "blocked_bot", "blocked_by_admin", "is_banned"), 10):
            c.execute(f"INSERT INTO users(user_id,created_at,{col}) VALUES(?, '2026-12-14 00:01:00', 1)", (uid,))
        c.executemany("INSERT INTO vip(user_id,expire_date) VALUES(?,?)", [
            (1, "2026-12-14"), (3, "2026-12-13"), (5, "2026-12-12"), (10, "2027-01-01")])
    yield
    db.close_all()


@pytest.mark.parametrize("target", GROUPS)
def test_preview_and_delivery_use_the_same_eligible_users(users, target):
    assert broadcast.count(target) == len(GROUPS[target])
    job = broadcast.begin({"target": target})
    assert job["total"] == len(GROUPS[target])
    assert list(broadcast.pending(job["job_id"], 2)) == [(u, True) for u in GROUPS[target]]
    with pytest.raises(RuntimeError):
        broadcast.begin({"target": "all"})


def test_unknown_target_never_widens_to_all(users):
    with pytest.raises(ValueError):
        broadcast.begin({"target": "invalid"})
    assert broadcast.interrupted() is None
    assert db.scalar("SELECT COUNT(*) FROM broadcast_targets") == 0


class Chat:
    """Emulate only the HTTP boundary; exercise the actual handlers and payloads."""

    def __init__(self):
        self.seq = itertools.count(100)
        self.answers = []
        self.sent = []
        self.edits = []
        self.finished = threading.Event()

    def request(self, token, method_url, params=None, **_):
        if method_url == "getMe":
            return {"id": 800, "first_name": "Offline", "username": "offline", "is_bot": True}
        if method_url == "answerCallbackQuery":
            self.answers.append(params)
            return True
        if method_url in ("deleteMessage", "editMessageText", "editMessageReplyMarkup"):
            self.edits.append(params)
            return True
        assert method_url in ("sendMessage", "copyMessage", "forwardMessage")
        uid = int(params["chat_id"])
        msg = {"message_id": next(self.seq), "chat": {"id": uid, "type": "private"},
               "date": 123, "text": params.get("text", "")}
        self.sent.append((method_url, msg, params, bot_sender.get_priority()))
        return msg

    @property
    def deliveries(self):
        return [(how, msg["chat"]["id"], p) for how, msg, p, level in self.sent if level == bot_sender.BULK]

    @property
    def last_admin_message(self):
        return next(item for item in reversed(self.sent) if item[1]["chat"]["id"] == ADMIN)

    @property
    def panel(self):
        return self.last_admin_message[1]

    @property
    def buttons(self):
        rows = json.loads(self.last_admin_message[2]["reply_markup"])["inline_keyboard"]
        return {button["callback_data"]: button["text"] for row in rows for button in row}

    def press(self, action, panel=None, uid=ADMIN):
        panel = panel or (self.panel if self.sent else {"message_id": 9, "chat": {"id": ADMIN, "type": "private"}, "date": 1})
        call = types.CallbackQuery.de_json({"id": str(next(self.seq)), "data": action, "message": panel,
                                            "from": {"id": uid, "first_name": "A", "is_bot": False}, "chat_instance": "x"})
        self.main.bot.process_new_callback_query([call])

    def say(self, text=None, uid=ADMIN, **media):
        msg = {"message_id": next(self.seq), "chat": {"id": uid, "type": "private"}, "date": 123,
               "from": {"id": uid, "first_name": "A", "is_bot": False}, **media}
        if text is not None:
            msg["text"] = text
        self.main.bot.process_new_messages([types.Message.de_json(msg)])
        return msg["message_id"]

    def confirm(self, action="broadcast_confirm"):
        self.press(action)
        assert self.finished.wait(4), "broadcast worker did not finish"


@pytest.fixture
def chat(users, monkeypatch):
    chat = Chat()
    monkeypatch.setattr(config, "ADMIN_ID", ADMIN)
    monkeypatch.setattr(config, "BOT_TOKEN", "123456:offline")
    monkeypatch.setattr(config, "BROADCAST_WORKERS", 2)
    # Keep the real priority/cancellation path; only remove test-time throttling.
    monkeypatch.setattr(bot_sender, "BURST", 100)
    monkeypatch.setattr(bot_sender, "_gate", bot_sender._Gate(2.8, 100))
    monkeypatch.setattr(bot_sender, "_light_gate", bot_sender._Gate(4, 100))
    monkeypatch.setattr(bot_sender, "_chat_pacer", bot_sender._ChatPacer(0))
    monkeypatch.setattr(bot_sender, "_stats", bot_sender._Stats())
    monkeypatch.setattr("requests.Session.request", lambda *a, **kw: pytest.fail("unexpected network access"))
    # main normally starts poller workers, timers and global hooks on import.
    spec = importlib.util.spec_from_file_location("offline_main", Path(__file__).parents[1] / "main.py")
    main = chat.main = importlib.util.module_from_spec(spec)
    with patch.dict(vars(apihelper), _make_request=chat.request):
        with (patch.object(threading.Thread, "start"), patch("memguard.register_pruner"),
              patch("services.dashboard.set_runtime"), patch("bot_challenge._bind"),
              patch("bot_wheel_media._bind"), patch("bot_backups._bind")):
            spec.loader.exec_module(main)
        main._bale_post_body = chat.request
        main.bot.threaded = False  # synchronous dispatch; bulk still runs in a real thread
        main.record_message = Mock()
        worker = main.broadcast_panel._worker

        def run(*args):
            try:
                worker(*args)
            finally:
                chat.finished.set()

        main.broadcast_panel._worker = run
        yield chat
        logging.getLogger().removeHandler(main.ERROR_COUNTER)
        main.db.conn.close()


def test_registered_handler_prompts_immediately_and_waits_for_confirmation(chat):
    chat.press("admin_broadcast")
    source = chat.say("پیام نمونه")
    assert "چه افرادی" in chat.panel["text"]
    assert chat.buttons == {**{"broadcast_target_" + t: label for t, label in broadcast.TARGETS.items()},
                            "broadcast_mode_cancel": "❌ لغو"}
    assert len(chat.sent) == 2 and not chat.deliveries
    chat.press("broadcast_confirm")
    chat.press("broadcast_target_bad")
    assert not chat.deliveries and broadcast.interrupted() is None
    chat.press("broadcast_target_vip")
    assert "VIP — ۲ نفر" in chat.panel["text"]
    assert chat.buttons["broadcast_confirm"] == "✅ تأیید و ارسال به VIP"
    assert not chat.deliveries
    chat.confirm()
    assert sorted((how, uid, p["message_id"]) for how, uid, p in chat.deliveries) == [
        ("copyMessage", 1, source), ("copyMessage", 5, source)]
    assert db.scalar("SELECT value FROM settings WHERE key='last_broadcast_stats'") == "2/2 (100%)"
    assert broadcast.interrupted() is None


@pytest.mark.parametrize(("origin", "mode", "method"), [
    ({"forward_date": 1000}, "copy", "copyMessage"),
    ({"forward_origin": {"type": "hidden_user", "sender_user_name": "origin", "date": 200}},
     "forward", "forwardMessage"),
])
def test_forwarded_media_asks_audience_before_attribution(chat, origin, mode, method):
    chat.press("admin_broadcast")
    src = chat.say(photo=[{"file_id": "a", "file_unique_id": "b", "width": 1, "height": 1}], **origin)
    assert "broadcast_target_today" in chat.buttons
    chat.press("broadcast_target_today")
    assert "broadcast_fwd_forward" in chat.buttons and "broadcast_confirm" not in chat.buttons
    chat.press("broadcast_fwd_" + mode)
    assert chat.sent[-2][0] == method
    chat.confirm()
    assert sorted((how, uid, p["message_id"]) for how, uid, p in chat.deliveries) == [
        (method, 6, src), (method, 7, src)]


def test_buttons_and_changing_target_keep_source_without_sending_controls(chat):
    chat.press("admin_broadcast")
    chat.say("source_*")
    chat.press("broadcast_target_all")
    chat.press("broadcast_buttons")
    chat.say("admin|bot:admin_panel")
    assert "مجاز نیست" in chat.panel["text"]
    chat.say("Home|bot:main_menu")
    chat.press("broadcast_change_target")
    chat.press("broadcast_target_free")
    chat.press("broadcast_preview")
    assert "غیر VIP — ۷ نفر" in chat.panel["text"]
    chat.confirm()
    assert sorted(uid for _, uid, _ in chat.deliveries) == GROUPS["free"]
    for how, _, params in chat.deliveries:
        assert how == "sendMessage" and params["text"] == "source_*" and "parse_mode" not in params
        assert json.loads(params["reply_markup"]) == {"inline_keyboard": [[{"text": "Home", "callback_data": "main_menu"}]]}


def test_admin_only_stale_panels_cancellation_and_expiry(chat):
    chat.press("admin_broadcast", uid=123)
    chat.press("admin_broadcast", {"message_id": 1, "chat": {"id": -123, "type": "group"}, "date": 1})
    assert not chat.sent
    chat.press("admin_broadcast")
    chat.main._text_handler_inner = Mock()
    chat.say("normal user", uid=100)
    chat.main._text_handler_inner.assert_called_once()
    chat.say("first")
    first = chat.panel
    chat.press("broadcast_target_vip", uid=123)
    assert chat.panel is first
    chat.press("broadcast_target_vip")
    confirm = chat.panel
    chat.say("replacement")
    latest = chat.panel
    chat.press("broadcast_target_all", first)
    chat.press("broadcast_confirm", confirm)
    assert chat.panel is latest
    chat.press("broadcast_target_week")
    chat.press("broadcast_confirm", confirm)
    chat.press("broadcast_mode_cancel")
    assert not chat.main.broadcast_panel.accepts(ADMIN)
    chat.press("admin_broadcast")
    chat.say("new draft")
    chat.press("broadcast_target_today")
    with patch("bot_broadcast.time.monotonic", return_value=float("inf")):
        chat.press("broadcast_confirm")
    assert not chat.main.broadcast_panel.accepts(ADMIN)
    assert not chat.deliveries and broadcast.interrupted() is None


def test_empty_group_and_preview_failure_are_recoverable(chat):
    db.execute("DELETE FROM vip")
    db.execute("UPDATE users SET vip_until=NULL")
    chat.press("admin_broadcast")
    chat.say("only a draft")
    chat.press("broadcast_target_vip")
    assert "گیرنده‌ای ندارد" in chat.answers[-1]["text"]
    with patch.object(chat.main.bot, "copy_message", side_effect=RuntimeError("bad copy")):
        chat.press("broadcast_target_all")
    assert "broadcast_confirm" not in chat.buttons
    chat.press("broadcast_preview")
    assert "broadcast_confirm" in chat.buttons
    chat.say("/cancel")
    assert not chat.main.broadcast_panel.accepts(ADMIN) and not chat.deliveries


def test_slow_preview_does_not_hold_lock_or_revive_cancelled_draft(chat):
    entered, release = threading.Event(), threading.Event()
    original = chat.main.bot.copy_message

    def slow(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return original(*args, **kwargs)

    chat.press("admin_broadcast")
    chat.say("delayed")
    with patch.object(chat.main.bot, "copy_message", side_effect=slow):
        thread = threading.Thread(target=chat.press, args=("broadcast_target_vip",))
        thread.start()
        try:
            assert entered.wait(2)
            assert not chat.main.broadcast_panel._lock.locked()
            chat.say("/cancel")
        finally:
            release.set()
            thread.join(timeout=3)
    assert not thread.is_alive() and not chat.main.broadcast_panel.accepts(ADMIN)
    assert not chat.deliveries


@pytest.mark.parametrize("in_flight", [False, True])
def test_double_tap_and_stop_do_not_start_overlapping_jobs(chat, monkeypatch, in_flight):
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(config, "BROADCAST_WORKERS", 1)
    chat.press("admin_broadcast")
    chat.say("test")
    chat.press("broadcast_target_all")
    confirm = chat.panel
    # Stop either before the rate gate or after an HTTP request is already in flight.
    obj, name = (chat.main, "_original_make_request") if in_flight else (chat.main.bot, "copy_message")
    original = getattr(obj, name)

    def slow(*args, **kwargs):
        if bot_sender.get_priority() == bot_sender.BULK:
            entered.set()
            assert release.wait(3)
        return original(*args, **kwargs)

    with patch.object(obj, name, side_effect=slow):
        chat.press("broadcast_confirm")
        try:
            assert entered.wait(2)
            job_id = broadcast.interrupted()["job_id"]
            stop = next(k for k in chat.buttons if k.startswith("broadcast_stop:"))
            chat.press("broadcast_confirm", confirm)
            chat.press("admin_broadcast")
            assert broadcast.interrupted()["job_id"] == job_id
            chat.press(stop)
        finally:
            release.set()
            assert chat.finished.wait(3)
    assert len(chat.deliveries) == int(in_flight) and broadcast.interrupted() is None
    chat.press("admin_broadcast")
    assert chat.main.broadcast_panel.accepts(ADMIN)


def test_restart_only_sends_pending_ids_even_after_midnight_and_new_signups(chat, monkeypatch):
    job = broadcast.begin({"admin_chat": ADMIN, "src_chat": ADMIN, "src_msg": 101, "target": "week",
                           "forward": "forward"})
    broadcast.record(job["job_id"], 7, "ok")  # out-of-order worker
    broadcast.record(job["job_id"], 5, "blocked")
    db.execute("UPDATE users SET blocked=1 WHERE user_id=6")
    db.execute("INSERT INTO users(user_id,created_at) VALUES(15,'2026-12-21 00:00:00')")
    db.close_all()
    monkeypatch.setattr(broadcast, "now", lambda: NOW + timedelta(days=7))
    assert chat.main.broadcast_panel.offer_resume(ADMIN)
    assert "این هفته" in chat.panel["text"]
    chat.confirm("bc_resume_go")
    assert [(how, uid) for how, uid, _ in chat.deliveries] == [("forwardMessage", 4)]
    assert db.scalar("SELECT blocked_bot FROM users WHERE user_id=5") == 1
    assert db.scalar("SELECT COUNT(*) FROM broadcast_targets") == 0
    assert db.scalar("SELECT value FROM settings WHERE key='last_broadcast_stats'") == "2/4 (50%)"


def test_pre_upgrade_resume_migrates_the_old_offset(chat):
    old = {"admin_chat": ADMIN, "active": 1, "src_chat": ADMIN, "src_msg": 777,
           "total": 9, "done": 7, "sent": 7, "failed": 0, "blocked": 0}
    db.execute("INSERT INTO settings(key,value) VALUES(?,?)", (broadcast.STATE_KEY, json.dumps(old)))
    chat.press("admin_broadcast")
    chat.confirm("bc_resume_go")
    assert sorted(uid for _, uid, _ in chat.deliveries) == [8, 9]
    assert broadcast.interrupted() is None


def test_ad_has_its_own_explicit_all_confirmation(chat):
    chat.press("admin_ad_mode")
    chat.say("https://example.org/ad")
    assert "همه" in chat.buttons["broadcast_confirm"] and not chat.deliveries
    chat.confirm()
    assert sorted(uid for _, uid, _ in chat.deliveries) == GROUPS["all"]
    for how, _, params in chat.deliveries:
        assert how == "sendMessage" and params["parse_mode"] == "Markdown"
        assert "broadcast_confirm" not in params["reply_markup"]
        assert "https://example.org/ad" in params["reply_markup"]


def test_documents_and_restore_mode_do_not_consume_each_others_uploads(chat):
    chat.say("/restore")
    chat.press("admin_broadcast")
    assert "بازیابی" in chat.answers[-1]["text"] and not chat.main.broadcast_panel.busy()
    chat.say("/cancel")
    chat.press("admin_broadcast")
    chat.say("/restore")
    assert not chat.main._restore_pending
    chat.say(document={"file_id": "doc", "file_unique_id": "file", "file_name": "article.pdf"})
    assert "broadcast_target_month" in chat.buttons
    chat.press("broadcast_target_month")
    chat.confirm()
    assert sorted(uid for _, uid, _ in chat.deliveries) == GROUPS["month"]


def test_blocked_and_failed_recipients_do_not_break_delivery(chat):
    chat.press("admin_broadcast")
    chat.say("check failures")
    chat.press("broadcast_target_all")
    original = chat.main.bot.copy_message

    def send(uid, **kwargs):
        if uid == 1:
            raise apihelper.ApiTelegramException("copyMessage", None, {
                "error_code": 403, "description": "Bot blocked"})
        if uid == 4:
            raise TimeoutError("not delivered")
        return original(uid, **kwargs)

    with patch.object(chat.main.bot, "copy_message", side_effect=send):
        chat.confirm()
    assert sorted(uid for _, uid, _ in chat.deliveries) == [2, 3, 5, 6, 7, 8, 9]
    assert broadcast.count("all") == 8 and broadcast.count("vip") == 1
    assert db.scalar("SELECT value FROM settings WHERE key='last_broadcast_stats'") == "7/9 (77%)"
    assert not chat.main.broadcast_panel.busy()


def test_restart_after_worker_error_keeps_buttons_and_only_the_confirmed_audience(chat):
    chat.press("admin_broadcast")
    chat.say("text with buttons")
    chat.press("broadcast_target_vip")
    chat.press("broadcast_buttons")
    chat.say("Home|bot:main_menu")
    with patch.object(broadcast, "pending", side_effect=RuntimeError("simulated interruption")):
        chat.confirm()
    assert not chat.deliveries and not chat.main.broadcast_panel.busy()
    db.execute("INSERT INTO vip(user_id,expire_date) VALUES(7,'2027-01-01')")
    chat.finished.clear()
    chat.press("admin_broadcast")
    chat.confirm("bc_resume_go")
    assert sorted(uid for _, uid, _ in chat.deliveries) == [1, 5]
    assert all(p["text"] == "text with buttons" and "main_menu" in p["reply_markup"] for _, _, p in chat.deliveries)
    assert broadcast.interrupted() is None


def test_damaged_checkpoint_does_not_disable_panel_and_cancelling_only_removes_this_job(chat):
    db.execute("INSERT INTO settings(key,value) VALUES(?,?)", (broadcast.STATE_KEY, "not json"))
    db.execute("INSERT INTO broadcast_targets(job_id,user_id,updated_at) VALUES('other',1,'now')")
    chat.press("admin_broadcast")
    assert chat.main.broadcast_panel.accepts(ADMIN)
    chat.say("/cancel")
    broadcast.begin({"admin_chat": ADMIN, "src_chat": ADMIN, "src_msg": 10, "target": "today"})
    chat.press("admin_broadcast")
    chat.press("bc_resume_cancel")
    assert not chat.main.broadcast_panel.busy() and broadcast.interrupted() is None
    assert db.rows("SELECT job_id FROM broadcast_targets") == [{"job_id": "other"}]
    assert not chat.deliveries


def test_long_form_request_errors_are_not_replayed_outside_the_gate(chat):
    with (patch.object(chat.main, "_bale_post_body", side_effect=bot_sender.RateLimited(60)) as body,
          patch.object(chat.main, "_original_make_request") as url,
          pytest.raises(bot_sender.RateLimited)):
        chat.main.bot.send_message(ADMIN, "پیام بلند" * 200)
    body.assert_called_once()
    url.assert_not_called()
    assert bot_sender._stats.snapshot()["429"] == 1
