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
        with db.tx() as c:
            c.executemany("INSERT INTO users(user_id,first_name,joined_at) VALUES(?,?,?)", [
                (11, "A", "2026-12-01T10:00:00+00:00"),
                (22, "B", "2026-12-01T10:00:00+00:00"),
                (33, "C", "2026-12-01T10:00:00+00:00"),
                (44, "D", "2026-12-01T10:00:00+00:00"),
            ])

    def tearDown(self):
        self.clock.stop()
        db.close_all()
        self.path_patch.stop()
        self.tmp.cleanup()

    def create(self, fee=0, minimum=0):
        return admin.challenge_start(24, 0, start_time="21:30", start_day="2026-12-05",
            entry_fee_toman=fee, min_participants=minimum, prizes={
                "1": {"xp": 5, "vip_days": 5, "cash_toman": 5},
                "2": {"xp": 9, "vip_days": 9, "cash_toman": 9},
                "3": {"xp": 12, "vip_days": 12, "cash_toman": 12}}, actor_id=999)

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
