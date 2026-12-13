"""Regression: an IP-level LinkedIn 429 during apply must not burn the
queue.

On Nov 22 2026 every queued job was marked 'failed' with
"unexpected: Page.goto: net::ERR_HTTP_RESPONSE_CODE_FAILURE" -- the same
throttle that walled search, but the apply worker had no concept of it.
Page-load refusals are transient: jobs go back to the queue, and three
in a row halt the worker and arm the standard hold.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import core.worker_base as worker_base
from core.storage import create_connection, requeue
from core.worker_base import WorkerSite, _is_page_load_error, run_worker

GOTO_429 = ("Page.goto: net::ERR_HTTP_RESPONSE_CODE_FAILURE at "
            "https://www.linkedin.com/jobs/view/123/")


def test_load_error_classification():
    assert _is_page_load_error(GOTO_429)
    assert _is_page_load_error(
        "Page.goto: Timeout 45000ms exceeded.")
    assert not _is_page_load_error("Element.click: Timeout 3000ms exceeded.")
    assert not _is_page_load_error("browser has been closed")
    assert not _is_page_load_error("")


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
        with conn:
            conn.execute("UPDATE jobs SET status=?, error=? WHERE job_id=?",
                         (status, error, jid))

    @staticmethod
    def log_event(conn, kind, job_id=None, detail=""):
        pass


class _Safety:
    def __init__(self, block_file: Path):
        self._block_file = block_file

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

    def note_search_block(self):
        until = (datetime.now(timezone.utc)
                 + timedelta(hours=3)).isoformat()
        self._block_file.write_text(
            f'{{"until": "{until}", "streak": 1}}', encoding="utf-8")
        return until


def _insert(conn, jid):
    with conn:
        conn.execute(
            "INSERT INTO jobs(job_id, title, company, url, status) "
            "VALUES (?, 'T', 'C', 'https://x/" + jid + "', 'queued')",
            (jid,))


def test_load_refusals_requeue_and_arm_hold(tmp_path, monkeypatch):
    conn = create_connection(tmp_path / "w.db")
    for i in range(4):
        _insert(conn, f"j{i}")

    jobs = [{"job_id": f"j{i}", "title": "T", "company": "C"}
            for i in range(4)]
    monkeypatch.setattr(worker_base, "claim",
                        lambda *a, **k: jobs.pop(0) if jobs else None)
    monkeypatch.setattr(worker_base.time, "sleep", lambda s: None)

    from core import config as config_mod
    monkeypatch.setattr(config_mod, "load",
                        lambda p: {"safety": {"first_run_dry_run": False}})

    def apply_job(page, cfg, job, answers, dry_run=False, conn=None):
        raise RuntimeError(GOTO_429)

    site = WorkerSite(
        label="LinkedIn", config_path=Path("config.yaml"),
        browser=_Browser(), storage=_Storage(conn),
        safety=_Safety(tmp_path / "hold.json"),
        apply_job=apply_job, forensic=lambda *a: None,
        load_answers=lambda: [],
    )
    out = run_worker(site, 1)
    conn = create_connection(tmp_path / "w.db")   # run_worker closed it

    # 3 strikes halt the worker: 3 attempted, none failed in the DB
    assert out["attempted"] == 3
    statuses = {r["job_id"]: r["status"] for r in
                conn.execute("SELECT job_id, status FROM jobs")}
    assert all(s == "queued" for s in statuses.values())  # queue intact
    errors = {r["job_id"]: r["error"] for r in
              conn.execute("SELECT job_id, error FROM jobs")}
    assert "requeued" in errors["j0"]
    assert (tmp_path / "hold.json").exists()   # hold armed for later runs
    conn.close()


def test_success_resets_the_load_streak(tmp_path, monkeypatch):
    conn = create_connection(tmp_path / "w2.db")
    for i in range(4):
        _insert(conn, f"j{i}")

    # 2 refusals, 1 healthy submission, then an element error: no halt
    # (streak was reset by the success) and the element error still ends
    # as a real 'failed'
    results = iter([GOTO_429, GOTO_429, "submitted", "ELEMENT_FAIL"])

    def apply_job(page, cfg, job, answers, dry_run=False, conn=None):
        r = next(results)
        if r == "ELEMENT_FAIL":
            raise RuntimeError("Element.click: boom")
        if r == GOTO_429:
            raise RuntimeError(r)
        return r

    jobs = [{"job_id": f"j{i}", "title": "T", "company": "C"}
            for i in range(4)]
    monkeypatch.setattr(worker_base, "claim",
                        lambda *a, **k: jobs.pop(0) if jobs else None)
    monkeypatch.setattr(worker_base.time, "sleep", lambda s: None)

    from core import config as config_mod
    monkeypatch.setattr(config_mod, "load",
                        lambda p: {"safety": {"first_run_dry_run": False}})

    storage = _Storage(conn)
    site = WorkerSite(
        label="LinkedIn", config_path=Path("config.yaml"),
        browser=_Browser(), storage=storage,
        safety=_Safety(tmp_path / "hold2.json"),
        apply_job=apply_job, forensic=lambda *a: None,
        load_answers=lambda: [],
    )
    out = run_worker(site, 1)
    conn = create_connection(tmp_path / "w2.db")  # run_worker closed it

    assert out["attempted"] == 4
    assert out["submitted"] == 1
    assert not (tmp_path / "hold2.json").exists()  # never hit 3 in a row
    statuses = {r["job_id"]: r["status"] for r in
                conn.execute("SELECT job_id, status FROM jobs")}
    assert statuses["j0"] == "queued"      # load refusal -> requeued
    assert statuses["j1"] == "queued"
    assert statuses["j2"] == "applied"     # healthy submit
    assert statuses["j3"] == "failed"      # element error -> failed
    conn.close()


def test_throttle_streak_requeues_only_its_own_casualties(
        tmp_path, monkeypatch):
    """A success resets the no-apply-button streak -- the jobs eaten by
    the EARLIER streak must not ride along when a later 5-streak halts
    the worker (the casualty list used to accumulate forever, requeuing
    stale skips and driving the skipped counter negative)."""
    conn = create_connection(tmp_path / "w3.db")
    for i in range(8):
        _insert(conn, f"j{i}")

    results = iter(["no_apply_button", "no_apply_button", "submitted",
                    "no_apply_button", "no_apply_button", "no_apply_button",
                    "no_apply_button", "no_apply_button"])

    def apply_job(page, cfg, job, answers, dry_run=False, conn=None):
        return next(results)

    jobs = [{"job_id": f"j{i}", "title": "T", "company": "C"}
            for i in range(8)]
    monkeypatch.setattr(worker_base, "claim",
                        lambda *a, **k: jobs.pop(0) if jobs else None)
    monkeypatch.setattr(worker_base.time, "sleep", lambda s: None)

    from core import config as config_mod
    monkeypatch.setattr(config_mod, "load",
                        lambda p: {"safety": {"first_run_dry_run": False}})

    site = WorkerSite(
        label="LinkedIn", config_path=Path("config.yaml"),
        browser=_Browser(), storage=_Storage(conn),
        safety=_Safety(tmp_path / "hold3.json"),
        apply_job=apply_job, forensic=lambda *a: None,
        load_answers=lambda: [],
    )
    out = run_worker(site, 1)
    conn = create_connection(tmp_path / "w3.db")  # run_worker closed it

    statuses = {r["job_id"]: r["status"] for r in
                conn.execute("SELECT job_id, status FROM jobs")}
    assert statuses["j0"] == "skipped"     # first streak's casualties
    assert statuses["j1"] == "skipped"     # stay skipped (not requeued)
    assert statuses["j2"] == "applied"     # the streak-resetting submit
    for i in range(3, 8):
        assert statuses[f"j{i}"] == "queued"   # the halting streak only
    assert out["skipped"] == 2                # never went negative
    conn.close()


def test_needs_answers_park_resets_the_throttle_streak(
        tmp_path, monkeypatch):
    """Parity with the serial appliers: anything other than a hidden
    Apply button breaks the streak. Four no-button results, a parked
    needs-answers job, then one more no-button must NOT halt the worker
    as a '5 in a row' streak (a parked job used to leave the streak
    intact, so the next no-button halted and requeued skipped rows)."""
    conn = create_connection(tmp_path / "w4.db")
    for i in range(6):
        _insert(conn, f"j{i}")

    from core.form_engine import NeedsAnswers
    results = iter(["no_apply_button", "no_apply_button", "no_apply_button",
                    "no_apply_button", NeedsAnswers("What is 2+2?"),
                    "no_apply_button"])

    def apply_job(page, cfg, job, answers, dry_run=False, conn=None):
        r = next(results)
        if isinstance(r, Exception):
            raise r
        return r

    jobs = [{"job_id": f"j{i}", "title": "T", "company": "C"}
            for i in range(6)]
    monkeypatch.setattr(worker_base, "claim",
                        lambda *a, **k: jobs.pop(0) if jobs else None)
    monkeypatch.setattr(worker_base.time, "sleep", lambda s: None)

    from core import config as config_mod
    monkeypatch.setattr(config_mod, "load",
                        lambda p: {"safety": {"first_run_dry_run": False}})

    site = WorkerSite(
        label="LinkedIn", config_path=Path("config.yaml"),
        browser=_Browser(), storage=_Storage(conn),
        safety=_Safety(tmp_path / "hold4.json"),
        apply_job=apply_job, forensic=lambda *a: None,
        load_answers=lambda: [],
    )
    out = run_worker(site, 1)
    conn = create_connection(tmp_path / "w4.db")  # run_worker closed it

    statuses = {r["job_id"]: r["status"] for r in
                conn.execute("SELECT job_id, status FROM jobs")}
    for i in range(4):
        assert statuses[f"j{i}"] == "skipped"
    assert statuses["j4"] == "needs_answers"
    assert statuses["j5"] == "skipped"   # streak was reset: not requeued
    assert out["attempted"] == 6         # worker never halted
    assert out["skipped"] == 5
    conn.close()
