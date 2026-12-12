"""v6.0 sender protocol tests; all transport is fake and no Bale request is made."""
import threading
import time

import pytest

import bot_sender


def test_29_successes_overlapping_429_and_floor(monkeypatch):
    now = [10.0]
    monkeypatch.setattr(bot_sender.time, "monotonic", lambda: now[0])
    gate = bot_sender._Gate(2.8, 3, 16)
    for _ in range(29):
        gate.acquire(now[0] + 1, bot_sender.BULK)
        gate.note_bulk_success()
        now[0] += .1
    assert gate.snapshot()["bulk_rate_per_sec"] == 16
    for _ in range(4):
        assert gate.note_429(2) == 2
    assert gate.snapshot()["bulk_rate_per_sec"] == 8
    for rate in (4, 2.5, 2.5):
        now[0] += 2.1
        assert gate.note_429(2) == 2
        assert gate.snapshot()["bulk_rate_per_sec"] == rate
    now[0] += 2.1
    gate.acquire(now[0] + 1, bot_sender.BULK)


def test_recovery_requires_success_and_respects_admin_ceiling(monkeypatch):
    now = [10.0]
    monkeypatch.setattr(bot_sender.time, "monotonic", lambda: now[0])
    gate = bot_sender._Gate(2.8, 3, 9)
    gate.note_429(2)
    now[0] += 100
    assert gate.snapshot()["bulk_rate_per_sec"] == 4.5
    gate.note_bulk_success()
    assert gate.snapshot()["bulk_rate_per_sec"] == 6
    now[0] += bot_sender.PROBE_TRIAL
    gate.note_bulk_success()
    now[0] += bot_sender.PROBE_WAIT0
    gate.note_bulk_success()
    assert gate.snapshot()["bulk_rate_per_sec"] == 9
    assert gate.set_bulk_rate(100) == 16
    assert gate.set_bulk_rate(1) == 2.5


def test_only_real_429_slows_and_separate_light_gate(monkeypatch):
    gate = bot_sender._Gate(2.8, 3, 16)
    light = bot_sender._Gate(4, 4, 16)
    monkeypatch.setattr(bot_sender, "_gate", gate)
    monkeypatch.setattr(bot_sender, "_light_gate", light)
    monkeypatch.setattr(bot_sender, "MAX_429_RETRIES", 0)
    for error in (ValueError("network"), bot_sender._BudgetExhausted(1), Exception("403")):
        with pytest.raises(type(error)):
            bot_sender.gated(lambda error=error: (_ for _ in ()).throw(error), "sendMessage", level=bot_sender.BULK)
        assert gate.snapshot()["bulk_rate_per_sec"] == 16
        gate._last_bulk = -float("inf")
    with pytest.raises(bot_sender.RateLimited):
        bot_sender.gated(lambda: (_ for _ in ()).throw(bot_sender.RateLimited(2)), "editMessageText", level=bot_sender.BULK)
    assert gate.pause_left() == 0
    assert light.pause_left() > 0
    assert gate.snapshot()["bulk_rate_per_sec"] == 16


def test_retry_after_header_and_no_artificial_cap():
    class Response:
        status_code = 429
        def __init__(self):
            self.headers = {"Retry-After": "300"}
        def __bool__(self):
            return False
    class Error(Exception):
        result = Response()
    exc = Error()
    assert bot_sender._is_rate_limit(exc)
    assert bot_sender._retry_after_of(exc) == 300
    gate = bot_sender._Gate(2.8, 3, 16)
    assert gate.note_429(300) == 300


def test_bulk_yields_briefly_but_cannot_starve():
    gate = bot_sender._Gate(2.8, 3, 16)
    gate._waiting[bot_sender.HIGH] = 1
    before = time.monotonic()
    gate.acquire(before + 1, bot_sender.BULK)
    assert .04 <= time.monotonic() - before < .5


def test_stop_interrupts_bulk_retry_after_without_another_request(monkeypatch):
    monkeypatch.setattr(bot_sender, "_gate", bot_sender._Gate(2.8, 3, 2))
    monkeypatch.setattr(bot_sender, "_light_gate", bot_sender._Gate(4, 4, 2))
    stop = threading.Event()
    attempts = []

    def send():
        attempts.append(1)
        stop.set()
        raise bot_sender.RateLimited(60)

    with bot_sender.send_guard(cancel_event=stop), pytest.raises(bot_sender.SendCancelled):
        bot_sender.gated(send, "copyMessage", level=bot_sender.BULK)
    assert attempts == [1]
    assert bot_sender._light_gate.pause_left() <= 61  # not the 120 s bulk cooldown
    assert bot_sender.gated(lambda: True, "answerCallbackQuery")


def test_stop_while_waiting_at_the_gate_releases_the_worker(monkeypatch):
    gate = bot_sender._Gate(2.8, 3, 2)
    monkeypatch.setattr(bot_sender, "_gate", gate)
    gate.note_429(60, bot_sender.BULK)
    waiting = threading.Event()
    stop = threading.Event()
    cancelled = threading.Event()
    original_wait = gate._cond.wait

    def on_wait(timeout):
        waiting.set()
        return original_wait(timeout)

    monkeypatch.setattr(gate._cond, "wait", on_wait)

    def worker():
        try:
            with bot_sender.send_guard(cancel_event=stop):
                bot_sender.gated(lambda: pytest.fail("unexpected send"), "sendMessage", level=bot_sender.BULK)
        except bot_sender.SendCancelled:
            cancelled.set()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert waiting.wait(1)
    stop.set()
    thread.join(timeout=2)
    assert cancelled.is_set() and not thread.is_alive()
    assert gate.snapshot()["waiting"]["bulk"] == 0


def test_large_broadcast_prunes_only_expired_chat_pacing_entries(monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(bot_sender.time, "monotonic", lambda: clock[0])
    pacer = bot_sender._ChatPacer(1)
    for uid in range(8200):
        clock[0] += 0.1
        pacer.wait(uid)
    assert len(pacer._last) < 100
    with pytest.raises(bot_sender.RateLimited):
        pacer.wait(8191, deadline=clock[0])
    pacer.wait(1, deadline=clock[0])


def test_non_json_http_429_preserves_retry_after(monkeypatch):
    from services import bale_api

    class Response:
        status_code = 429
        headers = None

        def __init__(self):
            self.headers = {"Retry-After": "240"}

        def json(self):
            raise ValueError("not JSON")

    monkeypatch.setattr(bale_api._session, "post", lambda *args, **kwargs: Response())
    with pytest.raises(bot_sender.RateLimited) as error:
        bale_api._raw_call("sendMessage", 1, None, {"chat_id": 42})
    assert error.value.retry_after == 240
