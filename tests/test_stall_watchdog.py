"""Tests for the worker stall watchdog (a wedged worker used to keep the
runner 'running' forever; only a manual process kill freed it)."""
import sys
import time
import types
from pathlib import Path

from core.runner_base import RunnerBase


def _stub(logs):
    return types.SimpleNamespace(
        log=lambda m: logs.append(m),
        site=types.SimpleNamespace(config_path=Path(__file__)))


def test_wedged_worker_is_killed_and_logged():
    logs = []
    # prints one line, then goes silent "forever" (like a worker stuck in
    # a Playwright call on a hung browser tab). Stall window must exceed
    # interpreter startup so the first line lands first.
    cmd = [sys.executable, "-c",
           "print('worker up', flush=True); import time; time.sleep(300)"]
    t0 = time.time()
    RunnerBase._spawn_and_wait(_stub(logs), [cmd], stall_minutes=0.15)
    elapsed = time.time() - t0
    assert elapsed < 60, "watchdog must not wait out the sleep"
    assert any("worker up" in l for l in logs)          # output pumped
    assert any("wedged" in l and "killing" in l for l in logs)


def test_healthy_workers_finish_normally():
    logs = []
    cmd = [sys.executable, "-c", "print('quick job'); print('done')"]
    t0 = time.time()
    RunnerBase._spawn_and_wait(_stub(logs), [cmd], stall_minutes=10)
    assert time.time() - t0 < 30
    assert any("quick job" in l for l in logs)
    assert not any("wedged" in l for l in logs)         # no false alarm


def test_active_worker_does_not_hide_stalled_sibling():
    logs = []
    stalled = [sys.executable, "-u", "-c", "import time; time.sleep(60)"]
    active = [sys.executable, "-u", "-c",
              "import time\nfor _ in range(20):\n print('working'); time.sleep(.1)"]
    failures = RunnerBase._spawn_and_wait(_stub(logs), [stalled, active],
                                          stall_minutes=0.02)
    assert len(failures) == 1
    assert failures[0].startswith("w1:")
    assert any(line.startswith("w1 silent") for line in logs)
    assert not any(line.startswith("w2 silent") for line in logs)
