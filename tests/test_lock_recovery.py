"""Regression coverage for process lock ownership and legacy PID markers."""
import os

import pytest

from core import safety


def test_own_pid_marker_without_a_lock_can_be_recovered(tmp_path):
    lock = tmp_path / ".lock"
    lock.write_text(str(os.getpid()), encoding="utf-8")
    safety.acquire_lock(lock)
    try:
        with pytest.raises(SystemExit):
            safety.acquire_lock(lock)
    finally:
        safety.release_lock(lock)
    assert not lock.exists()


def test_other_live_legacy_pid_still_blocks(tmp_path, monkeypatch):
    lock = tmp_path / ".lock"
    lock.write_text("4194304", encoding="utf-8")
    monkeypatch.setattr(safety, "pid_alive", lambda pid: True)
    with pytest.raises(SystemExit):
        safety.acquire_lock(lock)
    safety.release_lock(lock)
    assert lock.read_text(encoding="utf-8") == "4194304"


def test_stale_marker_is_overwritten(tmp_path, monkeypatch):
    lock = tmp_path / ".lock"
    lock.write_text("18972", encoding="utf-8")
    monkeypatch.setattr(safety, "pid_alive", lambda pid: False)
    safety.acquire_lock(lock)
    try:
        assert lock.read_text(encoding="utf-8") == str(os.getpid())
    finally:
        safety.release_lock(lock)


def test_run_lock_is_released_after_process_death(tmp_path):
    import subprocess
    import sys

    lock = tmp_path / ".lock"
    worker = subprocess.Popen(
        [sys.executable, "-u", "-c",
         "import sys, time; from pathlib import Path; "
         "from core.safety import acquire_lock; "
         "acquire_lock(Path(sys.argv[1])); print('ready'); time.sleep(60)",
         str(lock)],
        stdout=subprocess.PIPE, text=True)
    try:
        assert worker.stdout.readline().strip() == "ready"
        with pytest.raises(SystemExit):
            safety.acquire_lock(lock)
    finally:
        worker.kill()
        worker.wait(timeout=10)
        worker.stdout.close()
    safety.acquire_lock(lock)
    safety.release_lock(lock)


def test_pending_worker_lease_blocks_new_run(tmp_path):
    lock = tmp_path / ".lock"
    safety.acquire_lock(lock)
    with safety.supervised_worker(lock, 1, os.getpid()):
        safety.release_lock(lock)
        with pytest.raises(SystemExit, match="workers are still exiting"):
            safety.acquire_lock(lock)
    safety.acquire_lock(lock)
    safety.release_lock(lock)
