"""Tests for the notification module (channels that need the network or
a desktop are exercised with mocks; nothing here touches the network)."""
from unittest import mock

from core import notify
from core.storage import create_connection, log_event


def test_enabled_defaults_to_toast():
    # toast is the zero-setup default; empty config means toast only
    assert notify.enabled({}) is True
    assert notify.enabled({"notify": {"toast": False}}) is False


def test_send_dispatches_to_enabled_channels_only():
    cfg = {"notify": {"toast": False}}
    with mock.patch.object(notify, "_send_toast") as toast, \
         mock.patch.object(notify, "_send_email") as mail, \
         mock.patch.object(notify, "_send_telegram") as tg:
        assert notify.send("T", "B", cfg=cfg, log=lambda m: None) is False
        toast.assert_not_called()
        mail.assert_not_called()
        tg.assert_not_called()

    cfg = {"notify": {"toast": True}}
    with mock.patch.object(notify, "_send_toast", return_value=True) as t:
        assert notify.send("T", "B", cfg=cfg, log=lambda m: None) is True
        t.assert_called_once()


def test_send_never_raises():
    with mock.patch.object(notify, "_send_toast",
                           side_effect=RuntimeError("boom")):
        # channel failure is logged, not raised
        assert notify.send("T", "B", cfg={"notify": {"toast": True}},
                           log=lambda m: None) is False


def test_summarize_run_quiet_when_nothing_happened():
    send = mock.Mock(return_value=True)
    with mock.patch.object(notify, "send", send):
        cfg = {"notify": {"toast": True}}
        # no submissions, no parks, no walls -> no ping
        assert notify.summarize_run("LinkedIn", "search", {}, cfg=cfg,
                                    log=lambda m: None) is False
        send.assert_not_called()
        # submissions -> ping with the count
        assert notify.summarize_run(
            "LinkedIn", "run_all", {"applied": 4}, cfg=cfg,
            log=lambda m: None) is True
        send.assert_called_once()
        body = send.call_args[0][1]
        assert "submitted 4" in body


def test_summarize_run_surfaces_walls_and_parks():
    send = mock.Mock(return_value=True)
    with mock.patch.object(notify, "send", send):
        ok = notify.summarize_run(
            "LinkedIn", "apply",
            {"apply_throttle": 1, "needs_answers": 2}, cfg={},
            log=lambda m: None)
        assert ok is True
        body = send.call_args[0][1]
        assert "apply_throttle x1" in body
        assert "answers needed" in body


def test_events_since_counts_window(tmp_path):
    conn = create_connection(tmp_path / "n.db")
    log_event(conn, "applied", "1", "")
    log_event(conn, "applied", "2", "")
    log_event(conn, "needs_answers", "3", "q")
    out = notify.events_since(conn, 0)   # since epoch: everything
    assert out == {"applied": 2, "needs_answers": 1}
    conn.close()


def test_email_password_roundtrip():
    if not secretstore_available():
        import pytest
        pytest.skip("DPAPI not available")
    enc = notify.encrypt_password("hunter2")
    assert "hunter2" not in enc
    assert notify._decrypt_password(enc) == "hunter2"


def secretstore_available():
    from core import secretstore
    return secretstore.dpapi_available()
