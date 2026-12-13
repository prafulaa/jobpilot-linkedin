"""Tests for core.storage SQLite persistence and exports."""
import os
import sqlite3
import pytest
from core.storage import (
    SCHEMA_VERSION,
    applied_ids,
    applications_today,
    create_connection,
    export_csv,
    get_jobs,
    get_scoreable,
    has_event,
    live_days,
    log_event,
    mark,
    mark_many,
    outcome_stats,
    set_outcome,
    stats,
    upsert_job,
)


@pytest.fixture
def temp_db(tmp_path):
    db_file = tmp_path / "test_jobs.db"
    conn = create_connection(db_file)
    yield conn
    conn.close()


LEGACY_V1_SCHEMA = """
CREATE TABLE jobs (
    job_id        TEXT PRIMARY KEY,
    title         TEXT,
    company       TEXT,
    location      TEXT,
    posted        TEXT,
    description   TEXT,
    salary        TEXT,
    applicants    TEXT,
    url           TEXT,
    easy_apply    INTEGER DEFAULT 0,
    source        TEXT,
    discovered_at TEXT,
    score         REAL,
    score_detail  TEXT,
    status        TEXT DEFAULT 'discovered',
    applied_at    TEXT,
    error         TEXT
);
CREATE TABLE events (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     TEXT,
    kind   TEXT,
    job_id TEXT,
    detail TEXT
);
"""


def test_fresh_db_gets_latest_schema(tmp_path):
    conn = create_connection(tmp_path / "fresh.db")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    assert version == SCHEMA_VERSION
    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    assert {"outcome", "outcome_at", "search_group"} <= cols
    conn.close()


def test_legacy_db_is_upgraded(tmp_path):
    db_file = tmp_path / "legacy.db"
    legacy = sqlite3.connect(str(db_file))   # user_version defaults to 0
    legacy.executescript(LEGACY_V1_SCHEMA)
    legacy.execute(
        "INSERT INTO jobs (job_id, title, status) VALUES ('old1', 'Old Job', 'applied')")
    legacy.commit()
    legacy.close()

    conn = create_connection(db_file)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    assert version == SCHEMA_VERSION
    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    assert {"outcome", "outcome_at", "search_group"} <= cols
    # Pre-existing rows survive the migration.
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    conn.close()


def test_upgrade_is_idempotent(tmp_path):
    db_file = tmp_path / "legacy.db"
    legacy = sqlite3.connect(str(db_file))
    legacy.executescript(LEGACY_V1_SCHEMA)
    legacy.close()
    for _ in range(2):
        conn = create_connection(db_file)
        conn.close()   # second open must not fail on existing columns


def test_interrupted_migration_still_recovers(tmp_path):
    """A process that died between the ALTER statements and the
    user_version bump (columns present, version still 0) converges on
    the next open instead of failing or re-adding columns."""
    db_file = tmp_path / "half.db"
    legacy = sqlite3.connect(str(db_file))
    legacy.executescript(LEGACY_V1_SCHEMA)
    legacy.execute("ALTER TABLE jobs ADD COLUMN outcome TEXT")
    legacy.commit()
    legacy.close()

    conn = create_connection(db_file)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    assert {"outcome", "outcome_at", "search_group", "intended_resume"} <= cols
    conn.close()


def test_unchanged_schema_does_not_rewrite_the_file(tmp_path):
    """_migrate used to set user_version and commit on EVERY connect --
    one WAL frame plus a main-file rewrite with identical content per
    dashboard poll. An up-to-date DB must not be written at all."""
    db_file = tmp_path / "quiet.db"
    conn = create_connection(db_file)
    conn.close()
    (tmp_path / "quiet.db-wal").unlink(missing_ok=True)
    old = 1740000000.0
    os.utime(db_file, (old, old))

    conn = create_connection(db_file)
    conn.close()

    assert db_file.stat().st_mtime == old
    assert not (tmp_path / "quiet.db-wal").exists()


def test_outcomes(tmp_path):
    conn = create_connection(tmp_path / "out.db")
    upsert_job(conn, {"job_id": "9001", "title": "A", "company": "X"})
    upsert_job(conn, {"job_id": "9002", "title": "B", "company": "Y"})
    mark(conn, "9001", "applied")
    mark(conn, "9002", "applied")

    assert set_outcome(conn, "9001", "viewed") is True
    assert outcome_stats(conn) == {"viewed": 1, "unknown": 1}
    # A stronger later state replaces the weaker one...
    assert set_outcome(conn, "9001", "rejected") is True
    # ...but 'viewed' never downgrades a 'rejected'.
    assert set_outcome(conn, "9001", "viewed") is False
    assert outcome_stats(conn) == {"rejected": 1, "unknown": 1}
    # Unknown job_id is a no-op, not an error.
    assert set_outcome(conn, "nope", "viewed") is False
    conn.close()


def test_upsert_and_get_jobs(temp_db):
    job1 = {
        "job_id": "1001",
        "title": "Software Engineer",
        "company": "Acme Corp",
        "location": "Remote",
        "posted": "1d ago",
        "description": "Building Python applications and REST APIs.",
        "salary": "$100k",
        "applicants": "25",
        "url": "https://example.com/job/1001",
        "easy_apply": True,
        "source": "search",
    }
    is_new = upsert_job(temp_db, job1)
    assert is_new is True

    # Duplicate upsert updates fields but returns False
    job1_updated = dict(job1)
    job1_updated["applicants"] = "50"
    is_new2 = upsert_job(temp_db, job1_updated)
    assert is_new2 is False

    jobs = get_jobs(temp_db, "discovered")
    assert len(jobs) == 1
    assert jobs[0]["title"] == "Software Engineer"
    assert jobs[0]["applicants"] == "50"


def test_mark_and_stats(temp_db):
    job = {
        "job_id": "2001",
        "title": "Data Analyst",
        "company": "Beta Inc",
        "description": "Analyzing data with SQL and Power BI.",
    }
    upsert_job(temp_db, job)

    mark(temp_db, "2001", "queued", score=88.5, score_detail="high match")
    queued = get_jobs(temp_db, "queued")
    assert len(queued) == 1
    assert queued[0]["score"] == 88.5

    st = stats(temp_db)
    assert st["queued"] == 1
    assert st["total"] == 1

    mark(temp_db, "2001", "applied")
    applied = get_jobs(temp_db, "applied")
    assert len(applied) == 1
    assert applied[0]["applied_at"] is not None

    ids = applied_ids(temp_db)
    assert "2001" in ids
    assert applications_today(temp_db) == 1
    assert live_days(temp_db) == 1


def test_mark_many(temp_db):
    for i in range(3):
        upsert_job(temp_db, {"job_id": f"300{i}", "title": f"Dev {i}"})

    updates = [
        ("queued", None, 75.0, "ok", "3000"),
        ("queued", None, 85.0, "great", "3001"),
        ("skipped", "low_score", 40.0, "low", "3002"),
    ]
    mark_many(temp_db, updates)

    queued = get_jobs(temp_db, "queued")
    assert len(queued) == 2


def test_events_and_csv_export(temp_db, tmp_path):
    log_event(temp_db, "search_started", detail="keyword: python")
    assert has_event(temp_db, "search_started") is True
    assert has_event(temp_db, "nonexistent_event") is False

    # Test export CSV
    csv_file = tmp_path / "export.csv"
    exported = export_csv(temp_db, csv_file)
    assert exported.exists()
    content = exported.read_text(encoding="utf-8-sig")
    assert "job_id,title,company" in content


def test_claim_budget_and_full_metadata(tmp_path):
    from core.storage import claim_job, release_claim
    db = create_connection(tmp_path / "claims.db")
    for jid in ("1", "2", "3"):
        upsert_job(db, {"job_id": jid, "title": "Analyst", "source": "SOC",
                        "description": "security experience"})
        mark(db, jid, "queued")
    first = claim_job(db, run_id="run", max_apps=2, daily_cap=1)
    assert first["search_group"] == "SOC"
    assert first["description"] == "security experience"
    assert claim_job(db, run_id="run", max_apps=2, daily_cap=1) is None
    release_claim(db, first["job_id"])
    second = claim_job(db, run_id="run", max_apps=2, daily_cap=1)
    assert second["job_id"] != first["job_id"]
    release_claim(db, second["job_id"])
    assert claim_job(db, run_id="run", max_apps=2, daily_cap=1) is None
    db.close()


def test_interview_outcome_cannot_be_downgraded(tmp_path):
    db = create_connection(tmp_path / "outcomes.db")
    upsert_job(db, {"job_id": "1", "title": "Analyst"})
    mark(db, "1", "applied")
    assert set_outcome(db, "1", "interview")
    assert not set_outcome(db, "1", "viewed")
    assert db.execute("SELECT outcome FROM jobs").fetchone()[0] == "interview"
    db.close()


def test_worker_death_after_submit_intent_requires_review(tmp_path):
    from core.storage import claim_job, record_submission_intent, recover_interrupted_claims
    path = tmp_path / "recovery.db"
    db = create_connection(path)
    for job_id in ("before", "after"):
        upsert_job(db, {"job_id": job_id})
        mark(db, job_id, "queued")
    before = claim_job(db, run_id="interrupted")
    after = claim_job(db, run_id="interrupted")
    record_submission_intent(db, after["job_id"])
    db.close()

    db = create_connection(path)
    assert recover_interrupted_claims(db) == 2
    assert get_jobs(db, "uncertain")[0]["job_id"] == after["job_id"]
    assert claim_job(db, run_id="restart")["job_id"] == before["job_id"]
    assert claim_job(db, run_id="restart") is None
    db.close()


def test_application_history_reconciles_exact_uncertain_job(tmp_path):
    from core.outcomes import apply_outcomes
    from core.storage import claim_job, record_submission_intent, release_claim

    db = create_connection(tmp_path / "reconcile.db")
    upsert_job(db, {"job_id": "123", "title": "Analyst", "company": "Example"})
    mark(db, "123", "queued")
    claim_job(db, run_id="reconcile")
    record_submission_intent(db, "123")
    release_claim(db, "123")

    card = {"job_id": "123", "title": "Analyst", "company": "Example",
            "status_text": "Application was viewed"}
    apply_outcomes(db, [card], log=lambda message: None)
    job = db.execute("SELECT status, outcome FROM jobs").fetchone()
    assert tuple(job) == ("applied", "viewed")
    db.close()


def test_database_snapshot_restores_confirmed_job_and_outcome(tmp_path):
    from core.storage import backup_database
    source = tmp_path / "source.db"
    snapshot = tmp_path / "snapshot.db"
    restored = tmp_path / "restored.db"
    db = create_connection(source)
    upsert_job(db, {"job_id": "a", "title": "Analyst", "source": "SOC"})
    mark(db, "a", "applied")
    set_outcome(db, "a", "interview")
    backup_database(source, snapshot)
    db.close()
    backup_database(snapshot, restored)
    db = create_connection(restored)
    assert tuple(db.execute(
        "SELECT status, outcome, search_group FROM jobs").fetchone()
    ) == ("applied", "interview", "SOC")
    db.close()
    with pytest.raises(FileExistsError):
        backup_database(snapshot, restored)


def test_today_does_not_advance_warmup(tmp_path):
    db = create_connection(tmp_path / "warmup.db")
    upsert_job(db, {"job_id": "a"})
    mark(db, "a", "applied")
    assert applications_today(db) == 1
    assert live_days(db, include_today=False) == 0
    assert live_days(db) == 1
    db.close()


def test_five_workers_share_one_attempt_budget(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Barrier
    from core.storage import claim_job, release_claim

    path = tmp_path / "parallel.db"
    with closing(create_connection(path)) as db:
        for i in range(15):
            upsert_job(db, {"job_id": str(i)})
            mark(db, str(i), "queued")
    ready = Barrier(5, timeout=10)

    def worker(_):
        with closing(create_connection(path)) as db:
            ready.wait()
            claimed = []
            while job := claim_job(db, run_id="one-run", max_apps=7):
                claimed.append(job["job_id"])
                release_claim(db, job["job_id"])
            return claimed

    with ThreadPoolExecutor(max_workers=5) as pool:
        claims = [job for batch in pool.map(worker, range(5)) for job in batch]
    assert len(claims) == len(set(claims)) == 7
