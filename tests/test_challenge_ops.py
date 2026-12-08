"""Regression coverage for challenge signup, payment gating and deterministic ties."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from services import admin, bot_settings, challenge, challenge_ops, db
from services.common import AppError

NOW = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)


class ChallengeOpsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db.close_all()
        self.path_patch = patch.object(db, "_resolved_path", str(Path(self.tmp.name) / "challenge.db"))
        self.path_patch.start()
        db.migrate()
        challenge_ops.ensure_schema()
        self.clock = patch.object(admin, "now", return_value=NOW)
        self.clock.start()
        self.ops_clock = patch.object(challenge_ops, "now", return_value=NOW)
        self.ops_clock.start()
        with db.tx() as c:
            c.executemany("INSERT INTO users(user_id,first_name,joined_at) VALUES(?,?,?)", [
                (11, "A", "2026-12-01T10:00:00+00:00"),
                (22, "B", "2026-12-01T10:00:00+00:00"),
                (33, "C", "2026-12-01T10:00:00+00:00"),
                (44, "D", "2026-12-01T10:00:00+00:00"),
            ])

    def tearDown(self):
        self.clock.stop()
        self.ops_clock.stop()
        db.close_all()
        self.path_patch.stop()
        self.tmp.cleanup()

    def create(self, fee=0, minimum=0):
        return admin.challenge_start(24, 0, start_time="21:30", start_day="2026-12-05",
            entry_fee_toman=fee, min_participants=minimum, prizes={
                "1": {"xp": 5, "vip_days": 5, "cash_toman": 5},
                "2": {"xp": 9, "vip_days": 9, "cash_toman": 9},
                "3": {"xp": 12, "vip_days": 12, "cash_toman": 12}}, actor_id=999)

    def test_registration_can_be_closed_without_pausing_run(self):
        self.create(0)
        token=challenge.run_id(challenge.snapshot())
        admin.challenge_set_registration(token,False,999)
        self.assertEqual(challenge.snapshot()["challenge_status"],"scheduled")
        self.assertFalse(challenge_ops.registration_open(token))
        with self.assertRaises(AppError): challenge_ops.begin_join(11,token)
        admin.challenge_set_registration(token,True,999)
        self.assertTrue(challenge_ops.begin_join(11,token)["joined"])

    def test_announcement_placeholders_render_from_latest_configuration(self):
        text=challenge_ops.render_announcement(
            "شروع {{start_date}} ساعت {{start_time}} تا {{end_date}} {{duration}}\n{{prizes}}",
            cfg={"hours":240,"prizes":{"1":{"xp":1000,"vip_days":7,"cash_toman":0}},"entry_fee_toman":0},
            start_utc="2026-12-05 18:00:00",end_utc="2026-12-15 18:00:00")
        self.assertIn("۲۰۲۶-۱۲-۰۵ ساعت ۲۱:۳۰ تا ۲۰۲۶-۱۲-۱۵",text)
        self.assertIn("۲۴۰ ساعت",text)
        self.assertIn("رتبهٔ اول",text)
        self.assertIn("۱۰۰۰ XP",text)

    def test_test_announcement_is_sent_to_superadmin_with_current_template_values(self):
        self.create(0)
        token=challenge.run_id(challenge.snapshot())
        template="چالش در {{start_date}} ساعت {{start_time}}؛ جایزه {{prizes}}"
        with patch.object(admin.settings,"ADMIN_ID",999), patch.object(admin.bale_api,"send_message") as send:
            result=admin.challenge_test_message(999,"registration",template,24,"21:30","2026-12-05",
                {"1":{"xp":1000,"vip_days":7,"cash_toman":0}},0,0,"",token)
        self.assertTrue(result["sent"])
        sent_text=send.call_args.args[1]
        self.assertNotIn("{{start_time}}",sent_text)
        self.assertIn("۲۱:۳۰",sent_text)
        self.assertIn("رتبهٔ اول",sent_text)

    def test_lifecycle_and_payment_alerts_are_sent_once(self):
        self.create(100,minimum=10)
        token=challenge.run_id(challenge.snapshot())
        start=NOW+__import__('datetime').timedelta(minutes=10)
        end=start+__import__('datetime').timedelta(hours=24)
        bot_settings.set_value("challenge_start_utc",start.strftime("%Y-%m-%d %H:%M:%S"))
        bot_settings.set_value("challenge_end_utc",end.strftime("%Y-%m-%d %H:%M:%S"))
        for uid in range(5):
            db.execute("INSERT INTO challenge_payments(challenge_id,user_id,payload,amount_toman,status,created_at) VALUES(?,?,?,?,?,?)",
                (token,100+uid,f"alert-{uid}",100,"pending",NOW.isoformat()))
        class ImmediateThread:
            def __init__(self,target,args=(),**kwargs): self.target,self.args=target,args
            def start(self): self.target(*self.args)
        with (patch.object(admin.settings,"ADMIN_ID",999),
              patch.object(admin,"_send_challenge_admin_message") as notify,
              patch.object(admin.threading,"Thread",ImmediateThread)):
            admin.challenge_alerts(token,challenge.snapshot())
            first=notify.call_count
            admin.challenge_alerts(token,challenge.snapshot())
        self.assertGreaterEqual(first,3)
        self.assertEqual(notify.call_count,first)

    def test_finish_now_closes_registration_and_queues_settlement(self):
        self.create(0)
        token=challenge.run_id(challenge.snapshot())
        challenge.transition(token,"scheduled","active")
        with patch.object(admin.threading,"Thread") as worker:
            result=admin.challenge_finish_now(token,999)
        self.assertEqual(result["status"],"finishing")
        self.assertFalse(challenge_ops.registration_open(token))
        self.assertTrue(worker.return_value.start.called)
        with admin._CHALLENGE_FINISH_LOCK: admin._CHALLENGE_FINISH_JOBS.discard(token)

    def test_finish_now_requires_pending_payments_to_be_resolved(self):
        self.create(100)
        token=challenge.run_id(challenge.snapshot())
        challenge.transition(token,"scheduled","active")
        challenge_ops.begin_join(11,token)
        with self.assertRaises(AppError): admin.challenge_finish_now(token,999)

    def test_extend_updates_end_time_and_audits_actor(self):
        self.create(0)
        token=challenge.run_id(challenge.snapshot())
        challenge.transition(token,"scheduled","active")
        before=challenge.snapshot()["challenge_end_utc"]
        result=admin.challenge_extend(token,3,999)
        self.assertNotEqual(result["end_utc"],before)
        self.assertEqual(result["config"]["hours"],27)
        self.assertEqual(challenge_ops.audit(token,10)[0]["action"],"challenge_extended")

    def test_paid_entry_requires_success_and_is_idempotent(self):
        self.create(2500)
        token = challenge.run_id(challenge.snapshot())
        join = challenge_ops.begin_join(11, token)
        self.assertFalse(join["joined"])
        self.assertEqual(challenge_ops.participant(token, 11)["status"], "pending_payment")
        self.assertEqual(challenge_ops.begin_join(11, token)["payload"], join["payload"])
        self.assertTrue(challenge_ops.validate_checkout(join["payload"], 11, 25000))
        self.assertFalse(challenge_ops.validate_checkout(join["payload"], 22, 25000))
        self.assertFalse(challenge_ops.validate_checkout(join["payload"], 11, 25001))
        result = challenge_ops.payment_succeeded(join["payload"], 11, "charge-1", 25000)
        self.assertEqual(challenge_ops.participant(token, 11)["status"], "joined")
        self.assertTrue(result["tracking_code"].startswith("FZ-"))
        duplicate = challenge_ops.payment_succeeded(join["payload"], 11, "charge-1", 25000)
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["tracking_code"], result["tracking_code"])

    def test_free_entry_and_payment_failure_do_not_count_as_joined(self):
        self.create(0)
        token = challenge.run_id(challenge.snapshot())
        self.assertTrue(challenge_ops.begin_join(11, token)["joined"])
        challenge.cancel()
        self.create(100)
        token = challenge.run_id(challenge.snapshot())
        join = challenge_ops.begin_join(22, token)
        challenge_ops.fail_payment(join["payload"], "cancelled")
        self.assertEqual(challenge_ops.participant(token, 22)["status"], "not_joined")
        self.assertEqual(challenge_ops.participants(token)["items"][0]["payment_status"], "failed")

    def test_tied_first_splits_pool_and_following_ranks_keep_full_prizes(self):
        self.create(0)
        token = challenge.run_id(challenge.snapshot())
        for uid in (11, 22, 33, 44):
            challenge_ops.begin_join(uid, token)
            db.execute("UPDATE challenge_entries SET joined_at=? WHERE challenge_id=? AND user_id=?",
                       ("2026-12-05 18:00:00", token, uid))
        with db.tx() as c:
            for owner, clickers in ((11, (101, 102, 107)), (22, (103, 104, 108)), (33, (105, 109)), (44, (106,))):
                c.executemany("INSERT INTO users(user_id,first_name) VALUES(?,?) ON CONFLICT(user_id) DO NOTHING",
                              [(clicker, str(clicker)) for clicker in clickers])
                c.executemany("INSERT INTO clicks(owner_id,clicker_id,clicked_at,is_new_user) VALUES(?,?,?,1)",
                              [(owner, clicker, "2026-12-05 18:01:00") for clicker in clickers])
        got = challenge_ops.calculate_awards(token)
        self.assertEqual([(rank, row["owner_id"], row["award"]) for rank, row in got], [
            (1, 11, {"xp": 3, "vip_days": 3, "cash_toman": 3}),
            (1, 22, {"xp": 2, "vip_days": 2, "cash_toman": 2}),
            (2, 33, {"xp": 9, "vip_days": 9, "cash_toman": 9}),
            (3, 44, {"xp": 12, "vip_days": 12, "cash_toman": 12}),
        ])

    def test_cancel_refuses_new_signup_and_only_paid_users_are_refund_targets(self):
        self.create(200)
        token = challenge.run_id(challenge.snapshot())
        unpaid = challenge_ops.begin_join(11, token)
        paid = challenge_ops.begin_join(22, token)
        challenge_ops.payment_succeeded(paid["payload"], 22, "charge-2", 2000)
        targets = challenge_ops.refund_followup_targets(token)
        self.assertEqual([r["user_id"] for r in targets], [22])
        challenge.cancel()
        with self.assertRaises(AppError):
            challenge_ops.begin_join(33, token)


    def test_start_threshold_counts_confirmed_entries_only_and_cancels_atomically(self):
        self.create(fee=100,minimum=2)
        token=challenge.run_id(challenge.snapshot())
        paid=challenge_ops.begin_join(11,token)
        challenge_ops.payment_succeeded(paid["payload"],11,"charge-threshold",1000)
        pending=challenge_ops.begin_join(22,token)
        outcome=challenge.cancel_if_below_minimum(token,2)
        self.assertEqual(outcome,{"challenge_id":token,"minimum":2,"participants":1})
        self.assertEqual(challenge.snapshot()["challenge_status"],"cancelled")
        late=challenge_ops.payment_succeeded(pending["payload"],22,"charge-late",1000)
        self.assertTrue(late["late_payment"])
        self.assertEqual([r["user_id"] for r in challenge_ops.refund_followup_targets(token)],[11,22])

    def test_threshold_met_keeps_run_scheduled_for_start_transition(self):
        self.create(fee=0,minimum=2)
        token=challenge.run_id(challenge.snapshot())
        challenge_ops.begin_join(11,token); challenge_ops.begin_join(22,token)
        self.assertIsNone(challenge.cancel_if_below_minimum(token,2))
        self.assertEqual(challenge.snapshot()["challenge_status"],"scheduled")


if __name__ == "__main__":
    unittest.main()
