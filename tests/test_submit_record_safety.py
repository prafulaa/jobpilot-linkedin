"""Regression: a crash between the recorded submission intent and the
bookkeeping must park the job as 'uncertain', never 'failed'.

storage.record_submission_intent commits (status 'submitting') BEFORE the
platform's Submit click resolves. If bookkeeping afterwards raises (for
example a locked database), the worker's generic error path used to mark
the job 'failed' -- and the dashboard's "Retry parked" action re-armed a
SECOND submission for an application the platform may have accepted,
while the counters reported submitted=0.

Also pins the empty-claim message: a halted run (apply_run_stopped) must
not read like an empty queue.
"""
import sqlite3
from pathlib import Path

import core.worker_base as worker_base
from core.storage import (SubmissionUncertain, create_connection,
                          hold_for_review, log_event,
                          record_submission_intent)
from core.worker_base import WorkerSite, run_worker


class _Tab:
    def close(self):
        pass


class _Browser:
    def new_tab(self):
        return None, None, _Tab()

    def close_session(self, pw, ctx):
        pass

    @staticmethod
    def ensure_logged_in(page, log=None, challenge_wait=0):
        return True


class _Storage:
    def __init__(self, conn):
        self.conn = conn

    def connect(self):
        return self.conn

    @staticmethod
    def live_days(conn, include_today=False):
        return 5

    def mark(self, conn, jid, status, error=None):
        if status == "applied":
            # the fault: the 'applied' bookkeeping write hits a locked DB
            raise sqlite3.OperationalError("database is locked")
        with conn:
            conn.execute("UPDATE jobs SET status=?, error=? WHERE job_id=?",
                         (status, error, jid))

    @staticmethod
    def log_event(conn, kind, job_id=None, detail=""):
        log_event(conn, kind, job_id, detail)


class _Safety:
    @staticmethod
    def effective_cap(cfg, live_days):
        return 50

    @staticmethod
    def kill_switch_active():
        return False

    @staticmethod
    def inter_apply_delay(cfg=None):
        pass

    @staticmethod
    def log_needed_answer(job, question, options=None):
        pass


def _insert(conn, jid):
    with conn:
        conn.execute(
            "INSERT INTO jobs(job_id, title, company, url, status) "
            "VALUES (?, 'T', 'C', 'https://x/" + jid + "', 'queued')",
            (jid,))


def _patch_config(monkeypatch):
    from core import config as config_mod
    monkeypatch.setattr(config_mod, "load",
                        lambda p: {"safety": {"first_run_dry_run": False}})


def test_locked_db_after_submit_intent_parks_uncertain(tmp_path, monkeypatch):
    conn = create_connection(tmp_path / "w.db")
    _insert(conn, "j0")

    def apply_job(page, cfg, job, answers, dry_run=False, conn=None):
        record_submission_intent(conn, job["job_id"])   # status 'submitting'
        return "submitted"

    _patch_config(monkeypatch)
    monkeypatch.setattr(worker_base.time, "sleep", lambda s: None)

    site = WorkerSite(
        label="LinkedIn", config_path=Path("config.yaml"),
        browser=_Browser(), storage=_Storage(conn),
        safety=_Safety(),
        apply_job=apply_job, forensic=lambda *a: None,
        load_answers=lambda: [],
    )
    out = run_worker(site, 1, run_id="run-a1")
    conn = create_connection(tmp_path / "w.db")   # run_worker closed it

    assert out["submitted"] == 1     # counted before the bookkeeping
    row = conn.execute(
        "SELECT status, error FROM jobs WHERE job_id='j0'").fetchone()
    assert row["status"] == "uncertain"
    assert row["error"] == ("Check the platform application history "
                            "before retrying")
    events = [(r["kind"], r["detail"]) for r in conn.execute(
        "SELECT kind, detail FROM events ORDER BY id")]
    assert ("apply_attempt", "run-a1") in events
    assert ("apply_run_stopped", "run-a1") in events
    statuses = {r["status"] for r in conn.execute("SELECT status FROM jobs")}
    assert "failed" not in statuses
    conn.close()


def test_form_closed_before_submit_is_held_for_review(tmp_path, monkeypatch):
    """The form vanished before Submit was ever clicked: the run stops as
    'needs review', and the job must be waiting in that review -- not
    back at the top of the queue to stop the next run the same way (one
    real posting did exactly that seven runs running)."""
    conn = create_connection(tmp_path / "closed.db")
    _insert(conn, "j0")
    _insert(conn, "j1")

    def apply_job(page, cfg, job, answers, dry_run=False, conn=None):
        raise SubmissionUncertain("Form closed before confirmation -- "
                                  "check the platform application history "
                                  "before retrying")

    _patch_config(monkeypatch)
    monkeypatch.setattr(worker_base.time, "sleep", lambda s: None)
    site = WorkerSite(
        label="LinkedIn", config_path=Path("config.yaml"),
        browser=_Browser(), storage=_Storage(conn),
        safety=_Safety(),
        apply_job=apply_job, forensic=lambda *a: None,
        load_answers=lambda: [],
    )
    run_worker(site, 1, run_id="run-c1")
    conn = create_connection(tmp_path / "closed.db")   # run_worker closed it

    row = conn.execute(
        "SELECT status, error FROM jobs WHERE job_id='j0'").fetchone()
    assert row["status"] == "uncertain"            # waiting for a look
    assert row["error"].startswith("Form closed before confirmation")
    other = conn.execute(
        "SELECT status FROM jobs WHERE job_id='j1'").fetchone()
    assert other["status"] == "queued"             # never reached
    events = [(r["kind"], r["detail"]) for r in conn.execute(
        "SELECT kind, detail FROM events ORDER BY id")]
    assert ("apply_run_stopped", "run-c1") in events
    conn.close()


def test_hold_for_review_leaves_other_states_alone(tmp_path):
    """Only a claimed job can be held: one whose Submit click is on
    record keeps its own reason, and a finished one is never reopened."""
    conn = create_connection(tmp_path / "hold.db")
    for jid, status in (("h1", "applying"), ("h2", "submitting"),
                        ("h3", "applied"), ("h4", "queued"),
                        ("h5", "applying")):
        _insert(conn, jid)
        with conn:
            conn.execute("UPDATE jobs SET status=? WHERE job_id=?",
                         (status, jid))
    hold_for_review(conn, "h1", "Form closed before confirmation")
    hold_for_review(conn, "h2", "Form closed before confirmation")
    hold_for_review(conn, "h3", "Form closed before confirmation")
    hold_for_review(conn, "h4", "Form closed before confirmation")
    hold_for_review(conn, "missing", "x")
    rows = {r["job_id"]: (r["status"], r["error"]) for r in conn.execute(
        "SELECT job_id, status, error FROM jobs")}
    assert rows["h1"] == ("uncertain", "Form closed before confirmation")
    assert rows["h2"][0] == "submitting" and rows["h2"][1] is None
    assert rows["h3"][0] == "applied" and rows["h4"][0] == "queued"
    hold_for_review(conn, "h5")          # no reason: the standing wording
    assert rows["h5"][0] == "applying"
    assert conn.execute("SELECT error FROM jobs WHERE job_id='h5'"
                        ).fetchone()["error"].startswith("Check the platform")
    conn.close()


def test_empty_claim_names_the_halted_run(tmp_path, monkeypatch, capsys):
    """claim() returning None because the run was halted must not print
    the old generic 'no eligible jobs or application budget reached'."""
    conn = create_connection(tmp_path / "halt.db")
    _insert(conn, "j0")
    log_event(conn, "apply_run_stopped", detail="run-halt")

    _patch_config(monkeypatch)
    monkeypatch.setattr(worker_base.time, "sleep", lambda s: None)

    site = WorkerSite(
        label="LinkedIn", config_path=Path("config.yaml"),
        browser=_Browser(), storage=_Storage(conn),
        safety=_Safety(),
        apply_job=lambda *a, **k: "submitted",   # never reached
        forensic=lambda *a: None,
        load_answers=lambda: [],
    )
    out = run_worker(site, 1, run_id="run-halt")
    printed = capsys.readouterr().out

    assert out["attempted"] == 0
    assert "submission needs review" in printed
    assert "no eligible jobs" not in printed
    conn = create_connection(tmp_path / "halt.db")   # run_worker closed it
    row = conn.execute("SELECT status FROM jobs WHERE job_id='j0'").fetchone()
    assert row["status"] == "queued"   # queue untouched
    conn.close()
