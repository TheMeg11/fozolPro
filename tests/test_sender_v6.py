"""v6.0 sender protocol tests; all transport is fake and no Bale request is made."""
import threading
import time

import pytest

import bot_sender


def test_descending_rates_and_floor_pause(monkeypatch):
    now = [10.0]
    monkeypatch.setattr(bot_sender.time, "monotonic", lambda: now[0])
    gate = bot_sender._Gate(2.8, 3, 12.0)
    rates = []
    for _ in range(3):
        gate.note_429(1)
        rates.append(gate._bulk_base)
    assert rates == [6.0, 3.0, 2.0]
    assert gate.note_429(1) == bot_sender.FLOOR_PAUSE
    assert gate._bulk_base == 2.0


def test_ascending_probe_ladder_and_validation(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(bot_sender.time, "monotonic", lambda: now[0])
    gate = bot_sender._Gate(2.8, 3, 2.0)
    now[0] = 120.0
    gate._probe_tick(now[0])
    assert gate._bulk_base == 4.0
    assert gate._probe_trial_until == 150.0
    assert gate._stable_bulk_base == 2.0

    # Each completed level stabilizes, then a fresh probe_wait interval starts.
    for rate, validated_at, next_probe_at in (
        (4.0, 150.0, 270.0), (6.0, 300.0, 420.0), (9.0, 450.0, 570.0),
    ):
        now[0] = validated_at
        gate._probe_tick(validated_at)
        assert gate._stable_bulk_base == rate
        assert gate._probe_wait == bot_sender.PROBE_WAIT0
        now[0] = next_probe_at
        gate._probe_tick(next_probe_at)
        assert gate._bulk_base > rate
        assert gate._probe_level == gate._bulk_base
        assert gate._probe_trial_until == next_probe_at + bot_sender.PROBE_TRIAL
    now[0] = 600.0
    gate._probe_tick(now[0])
    assert gate._bulk_base == 12.0
    assert gate._stable_bulk_base == 12.0


def test_429_during_probe_halves_and_backs_off_probe_wait(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(bot_sender.time, "monotonic", lambda: now[0])
    gate = bot_sender._Gate(2.8, 3, 6.0)
    gate._probe_level = 6.0
    gate._probe_trial_until = 130.0
    gate.note_429(2)
    assert gate._bulk_base == 3.0
    assert gate._probe_trial_until == 0.0
    assert gate._probe_wait == min(bot_sender.PROBE_WAIT0 * 2, bot_sender.PROBE_WAIT_CAP)
    for _ in range(5):
        gate.note_429(2)
    assert gate._probe_wait == bot_sender.PROBE_WAIT_CAP
    gate._bulk_base = bot_sender.BULK_RATE_MIN
    assert gate.note_429(2) == bot_sender.FLOOR_PAUSE
    assert gate._bulk_base >= bot_sender.BULK_RATE_MIN


def test_bulk_yields_to_waiting_high_request():
    gate = bot_sender._Gate(2.8, 3, 12.0)
    gate._waiting[bot_sender.HIGH] = 1
    before = gate._bulk_tokens
    acquired = threading.Event()

    def take_bulk():
        gate.acquire(time.monotonic() + 2, bot_sender.BULK)
        acquired.set()

    worker = threading.Thread(target=take_bulk, daemon=True)
    worker.start()
    time.sleep(0.05)
    assert not acquired.is_set()
    assert gate._bulk_tokens == before
    with gate._cond:
        gate._waiting[bot_sender.HIGH] = 0
        gate._cond.notify_all()
    worker.join(timeout=1)
    assert acquired.is_set()


def test_bulk_rate_setter_does_not_change_interactive_rate():
    interactive = bot_sender._gate._base_rate
    assert bot_sender.set_bulk_rate(12.0) == 12.0
    assert bot_sender._gate._base_rate == interactive
    assert bot_sender.sender_speed()["max_bulk_rate"] == 12.0


def test_bulk_floor_cooldown_does_not_disable_interactive_sends(monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(bot_sender.time, "monotonic", lambda: clock[0])
    gate = bot_sender._Gate(2.8, 3, bot_sender.BULK_RATE_MIN)
    assert gate.note_429(2, bot_sender.BULK) == bot_sender.FLOOR_PAUSE
    # The real API window applies to everybody.
    with pytest.raises(bot_sender.RateLimited):
        gate.acquire(clock[0] + 1, bot_sender.HIGH)
    clock[0] += 3
    gate.acquire(clock[0], bot_sender.HIGH)
    gate.acquire(clock[0], bot_sender.NORMAL)
    with pytest.raises(bot_sender.RateLimited):
        gate.acquire(clock[0] + 1, bot_sender.BULK)
    assert gate.snapshot()["waiting"] == {"high": 0, "normal": 0, "bulk": 0}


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
