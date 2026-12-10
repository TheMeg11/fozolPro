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
