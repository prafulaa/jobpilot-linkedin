"""Tests for core.safety lock management and rate guards."""
import os
import pytest
from core.safety import (
    acquire_lock,
    check_kill_switch,
    effective_cap,
    kill_switch_active,
    lock_held_by_live_process,
    pid_alive,
    release_lock,
    inter_apply_delay,
)


def test_effective_cap():
    cfg = {"safety": {"daily_cap": 30}}
    # Warm-up ramp from the README: day 1 = 5, day 2 = 10, then full cap.
    assert effective_cap(cfg, live_days_seen=0) == 5
    assert effective_cap(cfg, live_days_seen=1) == 10
    assert effective_cap(cfg, live_days_seen=2) == 30
    assert effective_cap(cfg, live_days_seen=10) == 30
    # A configured cap below the ramp is never raised.
    small = {"safety": {"daily_cap": 3}}
    assert effective_cap(small, live_days_seen=0) == 3


def test_kill_switch(tmp_path):
    stop_file = tmp_path / "TEST_STOP"
    assert kill_switch_active(stop_file) is False

    stop_file.touch()
    assert kill_switch_active(stop_file) is True

    with pytest.raises(SystemExit):
        check_kill_switch(stop_file)


def test_lock_acquire_and_release(tmp_path):
    lock_file = tmp_path / ".test.lock"
    assert lock_file.exists() is False

    acquire_lock(lock_file, lock_name="test")
    assert lock_file.exists() is True
    assert int(lock_file.read_text().strip()) == os.getpid()

    # Releasing removes file
    release_lock(lock_file)
    assert lock_file.exists() is False


def test_pid_alive():
    current_pid = os.getpid()
    assert pid_alive(current_pid) is True
    # Test an absurdly large PID unlikely to exist
    assert pid_alive(9999999) is False


def test_inter_apply_delay_has_hard_floor(monkeypatch):
    """A config typo (0-second delays) can never become machine-gun
    submissions: the code enforces >= 5s between applications."""
    captured = {}

    def fake_sleep(lo, hi, label=""):
        captured["lo"], captured["hi"] = lo, hi

    monkeypatch.setattr("core.safety.sleep_random", fake_sleep)
    inter_apply_delay({"safety": {"delay_min_seconds": 0,
                                  "delay_max_seconds": 1}})
    assert captured["lo"] >= 5.0 and captured["hi"] >= captured["lo"] + 1
    inter_apply_delay({"safety": {"delay_min_seconds": 30,
                                  "delay_max_seconds": 60}})
    assert captured == {"lo": 30.0, "hi": 60.0}   # sane config untouched
