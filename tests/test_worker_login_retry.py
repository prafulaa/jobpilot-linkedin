"""Tests for the hardened worker login check."""
from core.worker_base import ensure_login_retry


class _FakeBrowser:
    def __init__(self, failures_before_success):
        self.calls = 0
        self.failures = failures_before_success

    def ensure_logged_in(self, page, log=None, challenge_wait=0):
        self.calls += 1
        if self.calls <= self.failures:
            raise TimeoutError("Page.goto: Timeout 60000ms exceeded")
        return True


def test_login_retry_survives_a_timeout(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    # the exact field failure: a heavy feed page times out once under
    # tab contention, succeeds on retry -- the worker must survive
    fb = _FakeBrowser(failures_before_success=1)
    logs = []
    assert ensure_login_retry(fb, None, logs.append) is True
    assert fb.calls == 2
    assert any("retrying" in m for m in logs)


def test_login_retry_gives_up_cleanly(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    fb = _FakeBrowser(failures_before_success=99)
    logs = []
    assert ensure_login_retry(fb, None, logs.append, attempts=2) is False
    assert fb.calls == 2               # bounded, no infinite loop


def test_login_retry_first_try_success(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    fb = _FakeBrowser(failures_before_success=0)
    assert ensure_login_retry(fb, None, lambda m: None) is True
    assert fb.calls == 1
