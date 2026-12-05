"""Offline regression tests: real temporary SQLite, no Bale calls or bot startup.

Run: python -m unittest discover -s tests -v
"""
import ast
import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from telebot import types as telegram_types

import app as api_module
import bot_challenge as bot
import bot_sender
import settings
import texts
from services import admin, bot_settings, challenge, db
from services.common import AppError, TEHRAN


NOW = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]


class DeferredThread:
    jobs = []

    def __init__(self, target, args=(), kwargs=None, **unused):
        self.target, self.args, self.kwargs = target, args, kwargs or {}
        self.jobs.append(self)

    def start(self):
        pass

    def run(self):
        return self.target(*self.args, **self.kwargs)


def inline_branch(state_name, namespace):
    """Execute the actual inline input branch without importing main's workers."""
    tree = ast.parse((ROOT / "main.py").read_text())
    branch = next(n for n in ast.walk(tree) if isinstance(n, ast.If)
                  and ast.unparse(n.test) == f"state[0] == '{state_name}'")
    fn = ast.FunctionDef(name="handle", args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]),
                         body=copy.deepcopy(branch.body), decorator_list=[])
    module = ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[]))
    exec(compile(module, "main.py:inline_branch", "exec"), namespace)
    return namespace["handle"]


class ChallengeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db.close_all()
        self.path_patch = patch.object(db, "_resolved_path", str(Path(self.tmp.name) / "challenge.db"))
        self.path_patch.start()
        db.migrate()
        self.bot = Mock()
        self.legacy_db = types.SimpleNamespace(
            get_setting=bot_settings.get, get_setting_int=bot_settings.get_int,
            get_broadcast_targets=Mock(return_value=[11, 22, 33]),
            get_top_hunters_window=Mock(return_value=[]), add_vip=Mock(),
            mark_user_blocked_bot=Mock(),
        )
        self.bindings = patch.multiple(bot, bot=self.bot, db=self.legacy_db, texts=texts,
                                      TEHRAN_TZ=TEHRAN, ADMIN_ID=999,
                                      to_persian_digits=str, sanitize_name=str,
                                      ApiTelegramException=type("ApiError", (Exception,), {}), create=True)
        self.bindings.start()
        self.clock = patch.object(admin, "now", return_value=NOW)
        self.clock.start()
        self.sleep = patch.object(bot.time, "sleep")
        self.sleep.start()
        DeferredThread.jobs = []

    def tearDown(self):
        self.sleep.stop()
        self.clock.stop()
        self.bindings.stop()
        db.close_all()
        self.path_patch.stop()
        self.tmp.cleanup()

    def start(self, **kwargs):
        return admin.challenge_start(24, 7, **kwargs)

    def token(self):
        return challenge.run_id(challenge.snapshot())

    def tick(self, current):
        with patch.object(bot, "_challenge_utcnow", return_value=current.replace(tzinfo=None)), \
                patch.object(bot.threading, "Thread", DeferredThread):
            bot._challenge_tick()

    def activate(self):
        self.start(start_time="21:30")
        self.assertTrue(challenge.transition(self.token(), "scheduled", "active"))

    def test_time_validation_and_persian_arabic_digits(self):
        for value, expected in [("00:00", "00:00"), ("۲۱:۳۰", "21:30"), ("٢٣:٥٩", "23:59"), (" 09:05 ", "09:05")]:
            with self.subTest(value=value):
                self.assertEqual(challenge.normalize_start_time(value), expected)
        for value in ["24:00", "12:60", "-1:00", "9:30", "12:00:00", "ab:cd", "", None]:
            with self.subTest(value=value), self.assertRaises(AppError):
                challenge.normalize_start_time(value)

    def test_default_midnight_compatibility(self):
        result = self.start()
        self.assertEqual(result["start_time"], "00:00")
        self.assertEqual(result["start_utc"], "2026-12-04 20:30:00")

    def test_miniapp_time_utc_and_duration(self):
        result = self.start(start_time="۲۱:۳۰")
        self.assertEqual(result["status"], "scheduled")
        self.assertEqual(result["start_time"], "21:30")
        self.assertEqual(result["start_utc"], "2026-12-05 18:00:00")
        self.assertEqual(result["end_utc"], "2026-12-06 18:00:00")
        self.assertEqual(result["remaining_sec"], 32 * 3600)
        self.assertEqual(bot_settings.get("challenge_announce_pending"), "1")

    def test_tomorrow_is_tehran_date_not_utc_date(self):
        late_utc = datetime(2026, 12, 31, 22, 0, tzinfo=timezone.utc)
        start, end, local, _ = challenge.window(late_utc, 1, "00:15")
        self.assertEqual(str(local.date()), "2027-01-02")
        self.assertEqual(start, "2027-01-01 20:45:00")
        self.assertEqual(end, "2027-01-01 21:45:00")

    def test_inline_and_miniapp_use_identical_windows(self):
        with patch.object(bot, "_challenge_now_tehran", return_value=NOW.astimezone(TEHRAN)):
            preview = bot._challenge_start_challenge_preview(24, 7, "21:30")
            actual = bot._challenge_start_challenge(24, 7, "21:30")
        self.assertEqual(preview, actual)
        self.assertIn("21:30", actual[2])
        self.assertEqual(admin.challenge_view()["start_utc"], actual[0])
        challenge.cancel()
        self.assertEqual(self.start(start_time="21:30")["end_utc"], actual[1])

    def test_invalid_time_does_not_write_partial_state(self):
        with self.assertRaises(AppError):
            self.start(start_time="24:00")
        self.assertEqual(challenge.snapshot(), {})

    def test_active_challenge_cannot_be_replaced(self):
        self.start()
        before = challenge.snapshot()
        with self.assertRaises(AppError):
            challenge.schedule({"challenge_start_time": "19:00"})
        self.assertEqual(challenge.snapshot(), before)

    def test_cancel_clears_pending_and_blocks_old_transitions(self):
        self.start()
        token = self.token()
        result = admin.challenge_cancel()
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(bot_settings.get("challenge_announce_pending"), "0")
        self.assertFalse(challenge.claim_announcement(token))
        self.assertFalse(challenge.transition(token, "scheduled", "active"))
        self.assertFalse(challenge.is_current(token))

    def test_stale_tick_cannot_reactivate_cancelled_challenge(self):
        self.start()
        stale = challenge.snapshot()
        challenge.cancel()
        with patch.object(challenge, "snapshot", return_value=stale):
            self.tick(NOW + timedelta(days=3))
        self.assertEqual(bot_settings.get("challenge_status"), "cancelled")
        self.assertEqual(DeferredThread.jobs, [])

    def test_stale_settlement_cannot_finish_or_reward_replacement(self):
        self.activate()
        old_token = self.token()
        challenge.cancel()
        self.start(start_time="21:30")
        self.assertEqual(bot._challenge_finish_and_settle(old_token), "")
        self.legacy_db.add_vip.assert_not_called()
        self.assertEqual(bot_settings.get("challenge_status"), "scheduled")

    def test_simultaneous_creation_is_atomic(self):
        def create_run(_):
            try:
                return challenge.schedule({"challenge_start_utc": "2026-12-05 18:00:00"})
            except AppError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            tokens = list(pool.map(create_run, range(2)))
        self.assertEqual(sum(token is not None for token in tokens), 1)

    def test_cancel_before_tick_emits_nothing(self):
        self.start()
        admin.challenge_cancel()
        self.tick(NOW + timedelta(days=3))
        self.assertEqual(DeferredThread.jobs, [])
        self.legacy_db.add_vip.assert_not_called()

    def test_announcement_claimed_once_and_uses_selected_time(self):
        self.start(start_time="21:30")
        self.tick(NOW)
        self.tick(NOW)
        self.assertEqual(len(DeferredThread.jobs), 1)
        job = DeferredThread.jobs[0]
        self.assertIn("21:30", job.args[0])
        self.assertEqual(job.kwargs["challenge_id"], self.token())
        self.assertEqual(bot_settings.get("challenge_announce_pending"), "0")

    def test_custom_announcement_is_preserved(self):
        self.start(start_time="21:30", announce_text="متن دلخواه")
        self.tick(NOW)
        self.assertEqual(DeferredThread.jobs[0].args[0], "متن دلخواه")

    def test_deferred_announcement_stops_if_cancelled_before_worker_runs(self):
        self.start()
        self.tick(NOW)
        admin.challenge_cancel()
        DeferredThread.jobs[0].run()
        self.bot.send_message.assert_not_called()

    def test_cancel_during_broadcast_stops_before_next_recipient(self):
        self.start()
        self.bot.send_message.side_effect = lambda *a, **k: admin.challenge_cancel()
        sent = bot._broadcast_to_all_users("announcement", challenge_id=self.token())
        self.assertEqual(sent, 1)
        self.bot.send_message.assert_called_once()

    def test_cancel_then_same_time_restart_does_not_revive_old_broadcast(self):
        self.start()
        self.tick(NOW)
        old_token = self.token()
        challenge.cancel()
        self.start()
        self.assertNotEqual(self.token(), old_token)
        DeferredThread.jobs[0].run()
        self.bot.send_message.assert_not_called()
        self.assertFalse(challenge.transition(old_token, "scheduled", "active"))

    def test_phase_change_stops_obsolete_announcement(self):
        self.start()
        self.tick(NOW)
        challenge.transition(self.token(), "scheduled", "active")
        DeferredThread.jobs[0].run()
        self.bot.send_message.assert_not_called()

    def test_counting_starts_at_selected_minute(self):
        self.start(start_time="21:30")
        bot_settings.set_value("challenge_announce_pending", "0")
        self.tick(datetime(2026, 12, 5, 17, 59, 59))
        self.assertEqual(bot_settings.get("challenge_status"), "scheduled")
        self.assertEqual(len(DeferredThread.jobs), 0)
        self.tick(datetime(2026, 12, 5, 18, 0, 0))
        self.assertEqual(bot_settings.get("challenge_status"), "active")
        self.assertEqual(len(DeferredThread.jobs), 1)
        challenge.cancel()
        DeferredThread.jobs[0].run()
        self.bot.send_message.assert_not_called()

    def test_cancelled_challenge_never_settles(self):
        self.activate()
        token = self.token()
        challenge.cancel()
        self.assertEqual(bot._challenge_finish_and_settle(token), "")
        self.legacy_db.add_vip.assert_not_called()
        self.assertEqual(bot_settings.get("challenge_status"), "cancelled")
        self.bot.send_message.assert_not_called()

    def test_settlement_happens_only_once(self):
        self.activate()
        self.legacy_db.get_top_hunters_window.return_value = [
            {"owner_id": 11, "first_name": "A", "snoops": 10},
            {"owner_id": 22, "first_name": "B", "snoops": 8},
            {"owner_id": 33, "first_name": "C", "snoops": 6},
        ]
        bot._challenge_finish_and_settle(self.token())
        self.assertEqual(self.legacy_db.add_vip.call_args_list,
                         [unittest.mock.call(11, 7), unittest.mock.call(22, 4), unittest.mock.call(33, 2)])
        self.assertEqual(bot._challenge_finish_and_settle(self.token()), "")
        self.assertEqual(self.legacy_db.add_vip.call_count, 3)

    def test_cancelling_result_broadcast_does_not_restore_finished_status(self):
        self.activate()
        self.bot.send_message.side_effect = lambda *a, **k: challenge.cancel()
        bot._challenge_finish_and_settle(self.token())
        self.bot.send_message.assert_called_once()
        self.assertEqual(bot_settings.get("challenge_status"), "cancelled")

    def test_envelope_reward_still_does_not_grant_vip(self):
        self.start(reward_type="envelope", reward_amount=500000, start_time="21:30")
        challenge.transition(self.token(), "scheduled", "active")
        self.legacy_db.get_top_hunters_window.return_value = [{"owner_id": 11, "first_name": "A", "snoops": 10}]
        bot._challenge_finish_and_settle(self.token())
        self.legacy_db.add_vip.assert_not_called()
        self.assertIn("500٬000", self.bot.send_message.call_args_list[0].args[1])

    def test_non_challenge_broadcast_is_not_cancelled(self):
        challenge.cancel()
        self.assertEqual(bot._broadcast_to_all_users("daily report"), 3)

    def test_old_challenge_without_run_id_is_supported(self):
        bot_settings.set_value("challenge_status", "scheduled")
        bot_settings.set_value("challenge_start_utc", "2026-12-05 18:00:00")
        bot_settings.set_value("challenge_end_utc", "2026-12-06 18:00:00")
        self.tick(datetime(2026, 12, 5, 18, 0, 0))
        self.assertEqual(bot_settings.get("challenge_status"), "active")
        self.assertEqual(admin.challenge_view()["start_time"], "21:30")

    def test_api_round_trip_and_validation(self):
        app = api_module.create_app()
        app.dependency_overrides[api_module.admin_user] = lambda: {"id": 999}
        with TestClient(app) as client:
            bad = client.post("/api/admin/challenge", json={"action": "start", "start_time": "25:00"})
            self.assertEqual(bad.status_code, 422)
            response = client.post("/api/admin/challenge", json={"action": "start", "start_time": "21:30"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["data"]["start_time"], "21:30")
            self.assertEqual(client.get("/api/admin/challenge").json()["data"]["start_time"], "21:30")
            self.assertEqual(client.post("/api/admin/challenge", json={"action": "cancel"}).json()["data"]["status"], "cancelled")
            self.assertEqual(bot_settings.get("challenge_announce_pending"), "0")

    def test_challenge_api_requires_admin(self):
        app = api_module.create_app()
        app.dependency_overrides[api_module.current_user] = lambda: {"user_id": -123}
        with TestClient(app) as client:
            response = client.post("/api/admin/challenge", json={"action": "start", "start_time": "21:30"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(challenge.snapshot(), {})

    def test_inline_hour_step_asks_for_start_time(self):
        namespace = self.inline_namespace('admin_challenge_hours', None, "24")
        inline_branch('admin_challenge_hours', namespace)()
        namespace['set_user_state'].assert_called_once_with(999, ('admin_challenge_start_time', 24))

    def test_inline_time_step_accepts_persian_time_and_rejects_invalid(self):
        # v5.4: بعد از ساعت، مرحلهٔ «روز شروع» می‌آید (دیگر مستقیم به جایزه نمی‌رود)
        namespace = self.inline_namespace('admin_challenge_start_time', 24, "۲۱:۳۰")
        handler = inline_branch('admin_challenge_start_time', namespace)
        handler()
        namespace['set_user_state'].assert_called_once_with(999, ('admin_challenge_start_day', (24, '21:30')))
        namespace['set_user_state'].reset_mock()
        namespace['text'] = "24:00"
        handler()
        namespace['set_user_state'].assert_not_called()

    def test_inline_day_step_accepts_relative_and_rejects_invalid(self):
        # v5.4: روز شروع — «۱» (= فردا) پذیرفته و به state جایزه منتقل می‌شود
        namespace = self.inline_namespace('admin_challenge_start_day', (24, '21:30'), "۱")
        with patch('services.challenge.normalize_start_day', return_value='2026-12-05') as mocked:
            inline_branch('admin_challenge_start_day', namespace)()
        mocked.assert_called_once_with("۱")
        namespace['set_user_state'].assert_called_once_with(
            999, ('admin_challenge_prize', (24, '21:30', '2026-12-05')))
        # ورودی نامعتبر → پیام خطا و ماندن در همان مرحله
        namespace['set_user_state'].reset_mock()
        namespace['text'] = "روز اشتباه"
        with patch('services.challenge.normalize_start_day',
                   side_effect=AppError('VALIDATION_ERROR', 'bad day', 422)):
            inline_branch('admin_challenge_start_day', namespace)()
        namespace['set_user_state'].assert_called_once_with(
            999, ('admin_challenge_start_day', (24, '21:30')))

    def test_inline_confirmation_retains_time_and_day(self):
        # v5.4: تأیید نهایی هم ساعت و هم روز شروع را نگه می‌دارد
        namespace = self.inline_namespace('admin_challenge_prize', (24, '21:30', '2026-12-05'), "7")
        with patch.object(bot, "_challenge_now_tehran", return_value=NOW):
            inline_branch('admin_challenge_prize', namespace)()
        namespace['set_user_state'].assert_called_once_with(
            999, ('admin_challenge_confirm', (24, 7, '21:30', '2026-12-05')))
        self.assertIn('21:30', self.bot.reply_to.call_args.args[1])
        self.assertIn('2026-12-05', self.bot.reply_to.call_args.args[1])

    def inline_namespace(self, state_name, value, text):
        return dict(state=(state_name, value), text=text, message=Mock(), chat_id=999,
                    bot=self.bot, texts=texts, types=telegram_types, PERSIAN_DIGITS="۰۱۲۳۴۵۶۷۸۹",
                    clear_user_state=Mock(), set_user_state=Mock(), cancel_markup=Mock(),
                    to_persian_digits=str, _challenge_prize_dict=bot._challenge_prize_dict,
                    _challenge_start_challenge_preview=bot._challenge_start_challenge_preview)


class SenderGuardTests(unittest.TestCase):
    def test_cancel_during_gate_wait_prevents_network_call(self):
        allowed = True
        def cancelled_while_waiting(*args):
            nonlocal allowed
            allowed = False
        call = Mock()
        with patch.object(bot_sender._gate, 'acquire', side_effect=cancelled_while_waiting), \
                bot_sender.send_guard(lambda: allowed):
            with self.assertRaises(bot_sender.SendCancelled):
                bot_sender.gated(call, 'sendMessage')
        call.assert_not_called()

    def test_cancel_during_429_backoff_prevents_retry(self):
        allowed = True
        def cancel(*args):
            nonlocal allowed
            allowed = False
        call = Mock(side_effect=bot_sender.RateLimited(1, '429'))
        with patch.object(bot_sender._gate, 'acquire'), \
                patch.object(bot_sender._gate, 'note_429', return_value=1), \
                patch.object(bot_sender._light_gate, 'note_429'), \
                patch.object(bot_sender.time, 'sleep', side_effect=cancel), \
                bot_sender.send_guard(lambda: allowed):
            with self.assertRaises(bot_sender.SendCancelled):
                bot_sender.gated(call, 'sendMessage', level=bot_sender.BULK)
        call.assert_called_once()

    def test_guard_is_scoped_and_restored(self):
        call = Mock(return_value='ok')
        with patch.object(bot_sender._gate, 'acquire'):
            with bot_sender.send_guard(lambda: False):
                with self.assertRaises(bot_sender.SendCancelled):
                    bot_sender.gated(call, 'sendMessage')
            self.assertEqual(bot_sender.gated(call, 'sendMessage'), 'ok')


if __name__ == '__main__':
    unittest.main()
