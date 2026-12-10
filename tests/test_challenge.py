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
from services import admin, bot_settings, challenge, challenge_ops, db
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
                                      TEHRAN_TZ=TEHRAN, ADMIN_ID=None,
                                      to_persian_digits=str, sanitize_name=str,
                                      ApiTelegramException=type("ApiError", (Exception,), {}), create=True)
        self.bindings.start()
        self.clock = patch.object(admin, "now", return_value=NOW)
        self.clock.start()
        self.ops_clock = patch.object(challenge_ops, "now", return_value=NOW)
        self.ops_clock.start()
        self.sleep = patch.object(bot.time, "sleep")
        self.sleep.start()
        DeferredThread.jobs = []

    def tearDown(self):
        self.sleep.stop()
        self.clock.stop()
        self.ops_clock.stop()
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

    def test_broadcast_button_parser_accepts_safe_bot_callbacks_and_urls(self):
        tree=ast.parse((ROOT/"main.py").read_text())
        nodes=[n for n in tree.body if isinstance(n,ast.Assign)
               and any(isinstance(t,ast.Name) and t.id=="BROADCAST_BOT_ACTIONS" for t in n.targets)]
        parser=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=="parse_button_definitions")
        namespace={"types":telegram_types,"to_persian_digits":str}
        exec(compile(ast.fix_missing_locations(ast.Module(body=nodes+[parser],type_ignores=[])),"main.py:broadcast-buttons","exec"),namespace)
        ok,markup=namespace["parse_button_definitions"]("🔍 تلهٔ من|bot:my_link_show\n📋 فضول‌ها|bot:snooplist_page_1\nسایت|https://example.com")
        self.assertTrue(ok)
        self.assertEqual(markup.keyboard[0][0].callback_data,"my_link_show")
        self.assertEqual(markup.keyboard[1][0].callback_data,"snooplist_page_1")
        self.assertEqual(markup.keyboard[2][0].url,"https://example.com")
        ok,_=namespace["parse_button_definitions"]("ادمین|bot:admin_panel")
        self.assertFalse(ok)

    def test_admin_broadcast_uses_persisted_targets_and_sends_sequentially(self):
        from services.admin import _run_broadcast
        from services.common import iso
        job_id="test-10k"
        created=iso()
        with db.tx() as conn:
            conn.execute("INSERT INTO broadcast_jobs(id,target,text,status,total,created_at) VALUES(?, 'all', ?, 'running', ?, ?)",
                         (job_id,"test message",100,created))
            conn.executemany("INSERT INTO broadcast_targets(job_id,user_id,status,updated_at) VALUES(?,?,'pending',?)",
                             [(job_id,uid,created) for uid in range(100)])
        sent=[]
        def sender(uid):
            sent.append(uid)
        with patch.object(admin.settings,"ADMIN_ID",12345), patch.object(admin.bale_api,"send_message") as notify_admin:
            _run_broadcast(job_id,list(range(100)),sender)
        self.assertEqual(sent,list(range(100)))
        notify_admin.assert_called_once()
        report=notify_admin.call_args.args[1]
        self.assertIn(job_id,report)
        self.assertIn("100",report)
        self.assertIn("دورهای اجراشده",report)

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
        self.assertIn("21:30", job.args[1])
        self.assertEqual(job.args[0], self.token())
        self.assertEqual(bot_settings.get("challenge_announce_pending"), "1")
        self.assertTrue(bot_settings.get("challenge_announce_claimed_at"))

    def test_challenge_broadcast_sends_delivery_report_to_superadmin(self):
        self.start()
        token=self.token()
        with patch.object(bot,"ADMIN_ID",999):
            bot._broadcast_to_all_users("test announcement",challenge_id=token,statuses=("scheduled",))
        self.assertEqual(self.bot.send_message.call_count,4)
        report=self.bot.send_message.call_args.args[1]
        self.assertIn("گزارش تحویل پیام چالش",report)
        self.assertIn("موفق: 3",report)

    def test_challenge_announcement_lists_each_rank_and_reward_on_separate_lines(self):
        self.start(prizes={"1":{"xp":1000,"vip_days":30,"cash_toman":500000},
                           "2":{"xp":200,"vip_days":7,"cash_toman":0},"3":{}})
        self.tick(NOW)
        announcement=DeferredThread.jobs[0].args[1]
        self.assertIn("🥇 *رتبهٔ اول:*\n  ✨ 1000 XP\n  👑 30 روز VIP\n  🧧 پاکت 500٬000 تومان",announcement)
        self.assertIn("🥈 *رتبهٔ دوم:*\n  ✨ 200 XP\n  👑 7 روز VIP",announcement)

    def test_custom_announcement_is_preserved(self):
        self.start(start_time="21:30", announce_text="متن دلخواه")
        self.tick(NOW)
        self.assertEqual(DeferredThread.jobs[0].args[1], "متن دلخواه")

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

    def test_cancelled_broadcast_does_not_send_admin_delivery_report(self):
        self.start()
        with patch.object(bot,"ADMIN_ID",999):
            self.bot.send_message.side_effect = lambda *a, **k: admin.challenge_cancel()
            bot._broadcast_to_all_users("announcement",challenge_id=self.token())
        self.assertEqual(self.bot.send_message.call_count,1)
        self.assertNotIn("گزارش تحویل پیام چالش",self.bot.send_message.call_args.args[1])

    def test_announcement_lease_heartbeat_prevents_second_worker_claim(self):
        self.start()
        token=self.token(); owner="worker-one"
        self.assertTrue(challenge.claim_announcement(token,claim_id=owner))
        self.assertTrue(challenge.renew_announcement(token,owner))
        self.assertFalse(challenge.claim_announcement(token,claim_id="worker-two"))
        self.assertFalse(challenge.renew_announcement(token,"worker-two"))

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
        self.start(prizes={"1":{"xp":0,"vip_days":7,"cash_toman":0},"2":{"xp":0,"vip_days":4,"cash_toman":0},"3":{"xp":0,"vip_days":2,"cash_toman":0}})
        challenge.transition(self.token(),"scheduled","active")
        token=self.token()
        from services import challenge_ops
        self._seed_scores(token, [(11, 3), (22, 2), (33, 1)])
        with patch.object(challenge_ops, "send_delivery", return_value=True):
            result=bot._challenge_finish_and_settle(token)
            self.assertEqual(bot._challenge_finish_and_settle(token), "")
        awards=challenge_ops.awards(token)
        self.assertEqual([(a["user_id"],a["vip_days"]) for a in awards],[(11,7),(22,4),(33,2)])
        self.assertEqual(len([d for d in challenge_ops.deliveries(token) if d["kind"]=="winner-result"]),3)
        self.legacy_db.add_vip.assert_not_called()
        self.assertIn("نتایج نهایی",result)

    def test_cancelling_result_broadcast_does_not_restore_finished_status(self):
        self.activate()
        self.bot.send_message.side_effect = lambda *a, **k: challenge.cancel()
        bot._challenge_finish_and_settle(self.token())
        self.bot.send_message.assert_called_once()
        self.assertEqual(bot_settings.get("challenge_status"), "cancelled")

    def test_envelope_reward_still_does_not_grant_vip(self):
        admin.challenge_start(24,0,start_time="21:30",start_day="2026-12-05",
            prizes={"1":{"xp":0,"vip_days":0,"cash_toman":500000},"2":{},"3":{}})
        token=self.token(); challenge.transition(token,"scheduled","active")
        from services import challenge_ops
        self._seed_scores(token,[(11,1)])
        with patch.object(challenge_ops,"send_delivery",return_value=True):
            result=bot._challenge_finish_and_settle(token)
        self.legacy_db.add_vip.assert_not_called()
        award=challenge_ops.awards(token)[0]
        self.assertEqual((award["cash_toman"],award["cash_status"]),(500000,"pending"))
        self.assertIn("500٬000",result)
        self.assertIn("در انتظار تسویهٔ دستی",result)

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
            response = client.post("/api/admin/challenge", json={"action": "start", "start_time": "21:30", "min_participants": 4})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["data"]["start_time"], "21:30")
            self.assertEqual(response.json()["data"]["config"]["min_participants"], 4)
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
            999, ('admin_challenge_fee', {'hours': 24, 'start_time': '21:30', 'start_day': '2026-12-05', 'vip1': 7}))
        self.assertIn('هزینهٔ ورود', self.bot.reply_to.call_args.args[1])

    def _seed_scores(self, token, scores):
        from services import challenge_ops
        for owner, count in scores:
            db.execute("INSERT INTO users(user_id,first_name,joined_at) VALUES(?,?,?) ON CONFLICT(user_id) DO NOTHING",
                       (owner,str(owner),"2026-12-01T10:00:00+00:00"))
            challenge_ops.begin_join(owner,token)
            db.execute("UPDATE challenge_entries SET joined_at=? WHERE challenge_id=? AND user_id=?",
                       ("2026-12-05 18:00:00",token,owner))
            clickers=range(owner*10,owner*10+count)
            for clicker in clickers:
                db.execute("INSERT INTO users(user_id,first_name) VALUES(?,?) ON CONFLICT(user_id) DO NOTHING",(clicker,str(clicker)))
                db.execute("INSERT INTO clicks(owner_id,clicker_id,clicked_at,is_new_user) VALUES(?,?,?,1)",
                           (owner,clicker,"2026-12-05 18:01:00"))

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
