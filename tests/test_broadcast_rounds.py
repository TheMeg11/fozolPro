"""Broadcast delivery state-machine tests with an in-process fake sender only."""
import os
import tempfile

import pytest

import bot_sender
import settings
from services import admin, db
from services.bale_api import BaleApiError


@pytest.fixture
def isolated_broadcast_db(monkeypatch):
    old_path, old_admin = settings.DB_PATH, settings.ADMIN_ID
    old_rate = bot_sender.sender_speed()["bulk_rate_per_sec"]
    tmp = tempfile.mkdtemp()
    settings.DB_PATH = os.path.join(tmp, "broadcast-test.db")
    settings.ADMIN_ID = 0  # report path cannot contact Bale
    db._resolved_path = None
    db.close_all()
    db.migrate()
    monkeypatch.setattr(admin.time, "sleep", lambda _seconds: None)
    yield
    db.close_all()
    db._resolved_path = None
    settings.DB_PATH, settings.ADMIN_ID = old_path, old_admin
    bot_sender.set_bulk_rate(old_rate)


def create_job(user_ids, text="safe test broadcast"):
    from services.common import iso
    job_id = "test-job"
    created = iso()
    with db.tx() as conn:
        conn.execute("INSERT INTO broadcast_jobs(id,target,text,status,total,created_at) VALUES(?, 'all', ?, 'running', ?, ?)",
                     (job_id, text, len(user_ids), created))
        conn.executemany("INSERT INTO users(user_id) VALUES(?)", [(uid,) for uid in user_ids])
        conn.executemany(
            "INSERT INTO broadcast_targets(job_id,user_id,status,updated_at) VALUES(?,?,'pending',?)",
            [(job_id, uid, created) for uid in user_ids],
        )
    return job_id


def statuses(job_id="test-job"):
    return {r["user_id"]: r["status"] for r in db.rows(
        "SELECT user_id,status FROM broadcast_targets WHERE job_id=?", (job_id,))}


def test_retries_429_targets_through_round_three_and_marks_final_state(isolated_broadcast_db):
    create_job([101, 102, 103, 104])
    calls = {}

    def fake_send(uid):
        calls[uid] = calls.get(uid, 0) + 1
        if uid in (102, 104):
            assert statuses()[uid] == "pending"
        if uid in (102, 104) and calls[uid] < 3:
            raise BaleApiError("BALE_RATE_LIMITED", "limited", 429)
        return {"ok": True}

    admin._run_broadcast("test-job", [101, 102, 103, 104], fake_send)
    assert statuses() == {101: "ok", 102: "ok", 103: "ok", 104: "ok"}
    assert calls == {101: 1, 102: 3, 103: 1, 104: 3}
    result = admin.broadcast_status("test-job")
    assert result["status_counts"]["ok"] == 4
    assert result["status_counts"]["failed_undelivered"] == 0


def test_permanent_429_is_failed_undelivered_only_after_three_rounds(isolated_broadcast_db):
    create_job([151])
    calls = []
    observed = []

    def fake_send(uid):
        calls.append(uid)
        observed.append(statuses()[uid])
        raise BaleApiError("BALE_RATE_LIMITED", "still limited", 429)

    admin._run_broadcast("test-job", [151], fake_send)
    assert len(calls) == 3
    assert observed == ["pending", "pending", "pending"]
    assert statuses()[151] == "failed_undelivered"


def test_resume_skips_already_ok_recipients(isolated_broadcast_db):
    create_job([201, 202])
    db.execute("UPDATE broadcast_targets SET status='ok' WHERE job_id=?", ("test-job",))
    calls = []
    admin._run_broadcast("test-job", [201, 202], calls.append)
    assert calls == []
    assert statuses() == {201: "ok", 202: "ok"}


def test_bot_blocked_is_excluded_from_future_targets(isolated_broadcast_db):
    create_job([301, 302])

    calls = []
    def fake_send(uid):
        calls.append(uid)
        if uid == 301:
            db.execute("UPDATE users SET blocked_bot=1 WHERE user_id=?", (uid,))
            raise BaleApiError("BOT_BLOCKED", "blocked", 409, {"description": "bot was blocked"})
        if calls.count(uid) == 1:
            raise BaleApiError("BALE_RATE_LIMITED", "limited", 429)
        return True

    admin._run_broadcast("test-job", [301, 302], fake_send)
    assert statuses() == {301: "blocked", 302: "ok"}
    assert calls.count(301) == 1
    assert calls.count(302) == 2
    assert 301 not in admin._targets("all")


def test_button_type_invalid_is_not_retried_and_logs_complete_payload(isolated_broadcast_db, caplog):
    create_job([401], text="complete payload text")
    calls = []

    def fake_send(uid):
        calls.append(uid)
        raise BaleApiError("BALE_API_ERROR", "rejected", 502,
                           {"description": "BUTTON_TYPE_INVALID: bad button"})

    with caplog.at_level("ERROR", logger="admin"):
        admin._run_broadcast("test-job", [401], fake_send)
    assert calls == [401]
    assert statuses()[401] == "failed_payload"
    assert "complete payload text" in caplog.text
    assert "BUTTON_TYPE_INVALID" in caplog.text


def test_network_failures_get_three_delayed_retries_then_round_retries(isolated_broadcast_db):
    create_job([501])
    calls = []

    def fake_send(uid):
        calls.append(uid)
        if len(calls) < 5:
            raise BaleApiError("BALE_UNAVAILABLE", "offline", 502)
        return True

    admin._run_broadcast("test-job", [501], fake_send)
    assert len(calls) == 5  # initial attempt + 3 same-round retries + next round
    assert statuses()[501] == "ok"


def test_speed_settings_and_api_enforce_new_bounds(isolated_broadcast_db):
    from fastapi.testclient import TestClient

    import app as api_module

    app = api_module.create_app()
    app.dependency_overrides[api_module.admin_user] = lambda: {"user_id": 1}
    with TestClient(app) as client:
        for rate in (2.5, 16):
            response = client.post("/api/admin/broadcast/speed", json={"gate_rate_per_sec": 2.8, "bulk_rate_per_sec": rate})
            assert response.status_code == 200
            assert admin.broadcast_speed()["bulk_rate_per_sec"] == rate
        for rate in (2.4, 16.1):
            assert client.post("/api/admin/broadcast/speed", json={
                "gate_rate_per_sec": 2.8, "bulk_rate_per_sec": rate}).status_code == 422
    db.kv_set("broadcast_bulk_rate", "1.0")
    admin.apply_saved_broadcast_speed()
    assert bot_sender.sender_speed()["bulk_rate_per_sec"] == 2.5
