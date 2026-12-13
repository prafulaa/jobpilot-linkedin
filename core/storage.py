"""Unified SQLite storage for JobPilot jobs and events.
Provides thread-safe, WAL-enabled storage with bulk updates, stats, and CSV export.
"""
import csv
import os
import sqlite3
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Dict, List, Optional, Set, Tuple

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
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
    error         TEXT,
    outcome       TEXT,
    outcome_at    TEXT,
    search_group  TEXT,
    intended_resume TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_queue ON jobs(status, score DESC, discovered_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_score ON jobs(score DESC, discovered_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_applied ON jobs(status, applied_at DESC);
CREATE TABLE IF NOT EXISTS events (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     TEXT,
    kind   TEXT,
    job_id TEXT,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    dry_run INTEGER NOT NULL,
    max_attempts INTEGER,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(kind, detail, job_id);
CREATE INDEX IF NOT EXISTS idx_events_kind_ts ON events(kind, ts);
"""

# Bump SCHEMA_VERSION and add ALTER statements here for every released
# change. Fresh databases are created at the latest version; existing ones
# (user_version 0) are recognised by their tables and upgraded step by step.
SCHEMA_VERSION = 3
UPGRADES: Dict[int, List[str]] = {
    2: [
        "ALTER TABLE jobs ADD COLUMN outcome TEXT",
        "ALTER TABLE jobs ADD COLUMN outcome_at TEXT",
        "ALTER TABLE jobs ADD COLUMN search_group TEXT",
    ],
    3: ["ALTER TABLE jobs ADD COLUMN intended_resume TEXT"],
}


def _table_columns(conn: sqlite3.Connection, table: str) -> Set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _alter_column(stmt: str) -> str:
    """Column name from 'ALTER TABLE jobs ADD COLUMN <name> <type>'."""
    tokens = stmt.split()
    return tokens[5] if len(tokens) >= 7 else ""


def _migrate(conn: sqlite3.Connection):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == 0:
        tables = {r[0] for r in
                  conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        version = 1 if "jobs" in tables else SCHEMA_VERSION
    migrated = False
    for target in sorted(UPGRADES):
        if version >= target:
            continue
        existing = _table_columns(conn, "jobs")
        for stmt in UPGRADES[target]:
            if _alter_column(stmt) not in existing:
                conn.execute(stmt)
        migrated = True
    # Setting user_version unconditionally rewrote page 1 with identical
    # content on EVERY connect (one WAL frame per dashboard poll) --
    # only write when the version actually moved.
    if migrated or version != SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def create_connection(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=8000")
    try:
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()
        if mode is None or str(mode[0]).lower() != "wal":
            print("  WARNING: database fell back to "
                  f"{mode[0] if mode else 'default'} journal mode -- "
                  "readers may block writers under load")
    except Exception as e:
        print(f"  WARNING: could not set WAL mode ({e}) -- readers "
              "may block writers under load")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def backup_database(source: Path, destination: Path):
    """Create a consistent SQLite snapshot, including committed WAL data."""
    source = source.resolve()
    destination = destination.resolve()
    if destination.exists():
        raise FileExistsError(f"Destination already exists: {destination}")
    with NamedTemporaryFile(dir=destination.parent, suffix=".db",
                            delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with (closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src,
              closing(sqlite3.connect(temporary)) as dst):
            tables = {row[0] for row in src.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"jobs", "events"} <= tables:
                raise ValueError("Source is missing JobPilot's jobs or events table")
            src.backup(dst)
            if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Snapshot failed SQLite integrity check")
        # Publish the completed snapshot without overwriting another file.
        os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def upsert_job(conn: sqlite3.Connection, job: Dict[str, Any]) -> bool:
    """Insert or refresh a listing without resetting application history."""
    return bool(upsert_jobs(conn, [job]))


def known_job_ids(conn: sqlite3.Connection) -> Set[str]:
    """Every job_id already in the DB -- one query per search run instead
    of a per-card SELECT."""
    return {r[0] for r in conn.execute("SELECT job_id FROM jobs")}


def upsert_jobs(conn: sqlite3.Connection, jobs: List[Dict[str, Any]]) -> int:
    """Bulk insert of NEW jobs (search pages): one existence check per
    batch, executemany writes, one commit. Rows already present are
    refreshed like upsert_job does. Returns how many were new."""
    if not jobs:
        return 0
    # Reserve the write transaction before checking IDs so concurrent search
    # batches cannot both report or insert the same job as new.
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        ids = list({j["job_id"] for j in jobs})
        existing = set()
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            placeholders = ", ".join("?" for _ in batch)
            existing.update(row[0] for row in conn.execute(
                f"SELECT job_id FROM jobs WHERE job_id IN ({placeholders})", batch))
        new_ids = set(ids) - existing
        conn.executemany(
            """INSERT INTO jobs (job_id, title, company, location, posted,
               description, salary, applicants, url, easy_apply, source,
               discovered_at, status, search_group)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'discovered',?)
               ON CONFLICT(job_id) DO UPDATE SET
                 title=COALESCE(excluded.title, jobs.title),
                 company=COALESCE(excluded.company, jobs.company),
                 location=COALESCE(excluded.location, jobs.location),
                 posted=COALESCE(excluded.posted, jobs.posted),
                 description=COALESCE(NULLIF(excluded.description, ''), jobs.description),
                 salary=COALESCE(excluded.salary, jobs.salary),
                 applicants=COALESCE(excluded.applicants, jobs.applicants),
                 url=COALESCE(excluded.url, jobs.url),
                 easy_apply=COALESCE(excluded.easy_apply, jobs.easy_apply),
                 search_group=COALESCE(jobs.search_group, excluded.search_group)""",
            [(j["job_id"], j.get("title"), j.get("company"),
              j.get("location"), j.get("posted"), j.get("description"),
              j.get("salary"), j.get("applicants"), j.get("url"),
              int(bool(j["easy_apply"])) if "easy_apply" in j else None,
              j.get("source"), utcnow(),
              j.get("search_group") or j.get("source")) for j in jobs])
    return len(new_ids)


def claim_job(conn: sqlite3.Connection, *, run_id: str = "",
              max_apps: Optional[int] = None,
              daily_cap: Optional[int] = None) -> Optional[dict]:
    """Claim one full job and reserve its budget in a single transaction.

    Workers and pipeline chunks share run_id. The attempt event prevents
    a dry-run or interrupted job being attempted twice during that run.
    In-flight jobs reserve daily slots until they finish or are released.
    """
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM events WHERE kind='apply_run_stopped' "
                        "AND detail=? LIMIT 1", (run_id,)).fetchone():
            return None
        attempts = conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind='apply_attempt' AND detail=?",
            (run_id,)).fetchone()[0]
        if max_apps is not None and attempts >= max_apps:
            return None
        if daily_cap is not None and daily_cap_reached(conn, daily_cap):
            return None
        row = conn.execute(
            """UPDATE jobs SET status='applying', error=NULL
               WHERE job_id = (
                   SELECT job_id FROM jobs WHERE status='queued'
                   AND NOT EXISTS (
                       SELECT 1 FROM events WHERE kind='apply_attempt'
                       AND detail=? AND events.job_id=jobs.job_id)
                   ORDER BY score DESC, discovered_at DESC, job_id LIMIT 1)
               RETURNING *""", (run_id,)).fetchone()
        if row is not None:
            conn.execute("INSERT INTO events(ts, kind, job_id, detail) "
                         "VALUES (?, 'apply_attempt', ?, ?)",
                         (utcnow(), row["job_id"], run_id))
    return dict(row) if row is not None else None


class SubmissionUncertain(Exception):
    """The platform may have accepted the application."""


def record_submission_intent(conn: sqlite3.Connection, job_id: str, intended_resume=None):
    with conn:
        updated = conn.execute(
            "UPDATE jobs SET status='submitting', applied_at=?, intended_resume=? "
            "WHERE job_id=? AND status='applying'", (utcnow(), intended_resume, job_id))
        if updated.rowcount != 1:
            raise RuntimeError("Application claim lost before submission")


def submission_intent_recorded(conn: sqlite3.Connection, job_id: str) -> bool:
    """Was a submission intent already recorded (status 'submitting')?
    Failure handlers look the row up instead of parsing exception text:
    once the platform may have accepted, the job must never be failed
    or re-armed."""
    return conn.execute(
        "SELECT 1 FROM jobs WHERE job_id=? AND status='submitting' LIMIT 1",
        (job_id,)).fetchone() is not None


def release_claim(conn: sqlite3.Connection, job_id: str):
    """Release an unfinished claim without retrying a possible submission."""
    with conn:
        conn.execute("UPDATE jobs SET status='queued' "
                     "WHERE job_id=? AND status='applying'", (job_id,))
        conn.execute("UPDATE jobs SET status='uncertain', "
                     "error='Check the platform application history before retrying' "
                     "WHERE job_id=? AND status='submitting'", (job_id,))


def hold_for_review(conn: sqlite3.Connection, job_id: str,
                    reason: str = "") -> None:
    """A submission that ended unclear before Submit was clicked: hold the
    job for review. release_claim alone would hand it back to the queue,
    where it is first in line again and stops the next run the same way."""
    with conn:
        conn.execute(
            "UPDATE jobs SET status='uncertain', error=? "
            "WHERE job_id=? AND status='applying'",
            (reason[:300] or "Check the platform application history "
                             "before retrying", job_id))


def requeue(conn: sqlite3.Connection, job_id: str, note: str = "") -> bool:
    """Return a job to the queue ONLY when no submission was started.
    A recorded submission intent ('submitting') must never be re-armed
    for a guaranteed duplicate application -- release_claim routes those
    to 'uncertain' instead. Returns True when the row was requeued."""
    with conn:
        cur = conn.execute(
            "UPDATE jobs SET status='queued', error=NULLIF(?, '') "
            "WHERE job_id=? AND status NOT IN "
            "('submitting', 'uncertain', 'applied')",
            (note or None, job_id))
        return cur.rowcount == 1


def recover_interrupted_claims(conn: sqlite3.Connection) -> int:
    """Recover after all workers have exited and while holding the run lock."""
    with conn:
        queued = conn.execute("UPDATE jobs SET status='queued' WHERE status='applying'")
        uncertain = conn.execute(
            "UPDATE jobs SET status='uncertain', "
            "error='Check the platform application history before retrying' "
            "WHERE status='submitting'")
    return queued.rowcount + uncertain.rowcount


def get_jobs(conn: sqlite3.Connection, status: str, limit: Optional[int] = None) -> List[sqlite3.Row]:
    # ties resolve NEWEST first: with a daily cap, stale ties must never
    # crowd out equally-scored fresh postings
    sql = ("SELECT * FROM jobs WHERE status = ? "
           "ORDER BY score DESC, discovered_at DESC")
    params: List[Any] = [status]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    return conn.execute(sql, params).fetchall()


def count_jobs(conn: sqlite3.Connection, status: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM jobs WHERE status = ?",
                        (status,)).fetchone()[0]


def job_headers(conn: sqlite3.Connection, statuses: Tuple[str, ...]) -> List[sqlite3.Row]:
    """Lightweight rows (no description blobs) for duplicate detection."""
    if not statuses:
        return []
    placeholders = ", ".join("?" for _ in statuses)
    return conn.execute(
        f"SELECT job_id, title, company, status FROM jobs WHERE status IN ({placeholders})",
        tuple(statuses)).fetchall()


def cross_board_headers(
    conn: sqlite3.Connection,
    sibling_dbs: List[Path],
    data_dir: Optional[Path] = None,
) -> List[Dict[str, str]]:
    """Lightweight headers of applied/active jobs on sibling boards."""
    if data_dir is not None:
        try:
            row = conn.execute("PRAGMA database_list").fetchone()
            db_file = row[2] if row and len(row) > 2 else ""
            if not db_file or db_file == ":memory:" or \
                    Path(db_file).resolve().parent != data_dir.resolve():
                return []
        except Exception:
            return []
    out: List[Dict[str, str]] = []
    for db_path in sibling_dbs:
        p = Path(db_path)
        if not p.is_file():
            continue
        tag = p.stem.replace("_jobs", "").replace("jobs", "li")
        try:
            uri = f"file:{p.resolve().as_posix()}?mode=ro"
            sconn = sqlite3.connect(uri, uri=True, timeout=1.0)
            try:
                rows = sconn.execute(
                    "SELECT job_id, title, company, status FROM jobs "
                    "WHERE status IN ('applied', 'applying', 'submitting', 'uncertain')"
                ).fetchall()
                for jid, title, company, st in rows:
                    out.append({
                        "job_id": f"{tag}:{jid}",
                        "title": title,
                        "company": company,
                        "status": st,
                    })
            finally:
                sconn.close()
        except Exception:
            continue
    return out


def get_scoreable(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    """Discovered jobs that have enough description text to score."""
    return conn.execute(
        """SELECT * FROM jobs WHERE status = 'discovered'
           AND description IS NOT NULL AND length(description) > 80"""
    ).fetchall()


def mark(
    conn: sqlite3.Connection,
    job_id: str,
    status: str,
    error: Optional[str] = None,
    score: Optional[float] = None,
    score_detail: Optional[str] = None
):
    sets, vals = ["status = ?", "error = ?"], [status, error]
    if score is not None:
        sets.append("score = ?")
        vals.append(score)
    if score_detail is not None:
        sets.append("score_detail = ?")
        vals.append(score_detail)
    if status == "applied" and error is None:
        sets.append("applied_at = COALESCE(applied_at, ?)")
        vals.append(utcnow())
    vals.append(job_id)
    conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE job_id = ?", vals)
    conn.commit()


def mark_many(conn: sqlite3.Connection, rows: List[Tuple]):
    """Bulk status update for triage: rows of (status, error, score, score_detail, job_id)."""
    if not rows:
        return
    conn.executemany(
        """UPDATE jobs SET status = ?, error = ?, score = ?,
           score_detail = ? WHERE job_id = ? AND (status IN ('discovered', 'queued') OR
           (status='skipped' AND score_detail LIKE 'Resume fit |%' AND
            (error LIKE 'score % below threshold %' OR
             error LIKE 'above experience level%' OR
             error LIKE 'duplicate posting%')))""",
        rows)
    conn.commit()


def set_outcome(conn: sqlite3.Connection, job_id: str, outcome: str,
                detail: str = ""):
    """Record a post-submission outcome ('viewed', 'rejected', ...) from
    the platform's own applications page. Never overwrites a recorded
    outcome with a vaguer 'viewed' state."""
    ranked = {"viewed": 0, "downloaded": 1, "rejected": 2,
              "withdrawn": 2, "interview": 3}
    if outcome not in ranked:
        return False
    row = conn.execute("SELECT outcome FROM jobs WHERE job_id = ?",
                       (job_id,)).fetchone()
    if row is None:
        return False
    old = row["outcome"]
    if old == outcome or (old in ranked and ranked[old] > ranked[outcome]):
        return False
    conn.execute(
        "UPDATE jobs SET outcome = ?, outcome_at = ? WHERE job_id = ?",
        (outcome, utcnow(), job_id))
    log_event(conn, "outcome", job_id, f"{outcome} {detail}".strip())
    return True


def outcome_stats(conn: sqlite3.Connection) -> Dict[str, int]:
    """Conversion funnel over submitted applications."""
    return {
        str(r["outcome"] or "unknown"): r["c"]
        for r in conn.execute(
            """SELECT outcome, COUNT(*) AS c FROM jobs
               WHERE status = 'applied' GROUP BY outcome""")
    }


def log_event(conn: sqlite3.Connection, kind: str, job_id: Optional[str] = None, detail: str = ""):
    conn.execute("INSERT INTO events (ts, kind, job_id, detail) VALUES (?,?,?,?)",
                 (utcnow(), kind, job_id, detail))
    conn.commit()


def has_event(conn: sqlite3.Connection, kind: str) -> bool:
    return conn.execute("SELECT 1 FROM events WHERE kind = ? LIMIT 1",
                        (kind,)).fetchone() is not None


def applied_ids(conn: sqlite3.Connection) -> Set[str]:
    return {r["job_id"] for r in
            conn.execute("SELECT job_id FROM jobs WHERE status = 'applied'")}


def local_day_bounds(now: Optional[datetime] = None) -> Tuple[str, str]:
    """Return UTC boundaries for the scheduler's local calendar day."""
    day = (now or datetime.now()).astimezone().date()
    start = datetime.combine(day, time.min).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time.min).astimezone(timezone.utc)
    return start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")


def applications_today(conn: sqlite3.Connection) -> int:
    """Confirmed submissions in the scheduler's local day."""
    return conn.execute(
        """SELECT COUNT(*) FROM jobs WHERE status='applied' AND error IS NULL
           AND applied_at >= ? AND applied_at < ?""", local_day_bounds()
    ).fetchone()[0]


def daily_cap_reached(conn: sqlite3.Connection, cap: int) -> bool:
    """Applications confirmed today plus in-flight jobs (they reserve a
    daily slot until they finish or are released). Shared by claim_job
    and the worker's empty-queue message so both agree on the cap."""
    start, end = local_day_bounds()
    active = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE status='applying' OR (status IN ('submitting','uncertain') "
        "AND applied_at >= ? AND applied_at < ?)", (start, end)).fetchone()[0]
    return applications_today(conn) + active >= cap


def live_days(conn: sqlite3.Connection, *, include_today: bool = True) -> int:
    """Count local submission dates, optionally excluding the current day."""
    rows = conn.execute(
        """SELECT DISTINCT date(applied_at, 'localtime') FROM jobs
           WHERE status='applied' AND error IS NULL AND applied_at IS NOT NULL
           AND (? OR applied_at < ?)""", (include_today, local_day_bounds()[0]))
    return sum(day is not None for (day,) in rows)


def start_run(conn: sqlite3.Connection, run_id: str, action: str,
              dry_run: bool, max_attempts: Optional[int]):
    with conn:
        conn.execute("UPDATE runs SET status='interrupted', finished_at=? "
                     "WHERE status='running'", (utcnow(),))
        conn.execute(
            "INSERT INTO runs(run_id, action, started_at, status, dry_run, max_attempts) "
            "VALUES (?, ?, ?, 'running', ?, ?)",
            (run_id, action, utcnow(), int(dry_run), max_attempts))


def finish_run(conn: sqlite3.Connection, run_id: str, status: str,
               error: Optional[str] = None):
    with conn:
        conn.execute("UPDATE runs SET status=?, finished_at=?, error=? WHERE run_id=?",
                     (status, utcnow(), error, run_id))


def scheduled_today(conn: sqlite3.Connection, label: str, day: str) -> bool:
    """Honor the shared marker and records made by either legacy scheduler."""
    return conn.execute(
        """SELECT 1 FROM events WHERE
           (kind IN ('auto_run', 'scheduled_run') AND detail = ?)
           OR (kind='supervisor_run' AND detail = ?) LIMIT 1""",
        (day, f"{label}:{day}")).fetchone() is not None


def stats(conn: sqlite3.Connection) -> Dict[str, int]:
    out = {"total": 0}
    for r in conn.execute("SELECT status, COUNT(*) AS c FROM jobs GROUP BY status"):
        out[r["status"]] = r["c"]
        out["total"] += r["c"]
    return out


def track_analytics(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Close the feedback loop: conversion funnel broken down by track and resume."""
    rows = conn.execute(
        """SELECT COALESCE(NULLIF(TRIM(search_group), ''), 'General') AS track,
                  COALESCE(NULLIF(TRIM(intended_resume), ''), '') AS resume_raw,
                  COUNT(*) AS applied,
                  SUM(CASE WHEN outcome IN ('viewed', 'interview') THEN 1 ELSE 0 END) AS positive,
                  SUM(CASE WHEN outcome = 'viewed' THEN 1 ELSE 0 END) AS viewed,
                  SUM(CASE WHEN outcome = 'interview' THEN 1 ELSE 0 END) AS interview,
                  SUM(CASE WHEN outcome = 'rejected' THEN 1 ELSE 0 END) AS rejected
           FROM jobs
           WHERE status = 'applied'
           GROUP BY track, resume_raw
           ORDER BY applied DESC, positive DESC"""
    ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        applied = int(r["applied"] or 0)
        positive = int(r["positive"] or 0)
        resume_name = str(r["resume_raw"] or "").split(" ", 1)[0] or "default"
        out.append({
            "track": r["track"],
            "resume": resume_name,
            "applied": applied,
            "viewed": int(r["viewed"] or 0),
            "interview": int(r["interview"] or 0),
            "rejected": int(r["rejected"] or 0),
            "response_rate": round(100.0 * positive / applied, 1) if applied else 0.0,
        })
    return out


def export_csv(conn: sqlite3.Connection, out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    rows = conn.execute(
        """SELECT job_id, title, company, location, salary, score, status,
                  outcome, search_group, applied_at, url, intended_resume FROM jobs
           ORDER BY COALESCE(applied_at, '') DESC, discovered_at DESC"""
    ).fetchall()
    with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["job_id", "title", "company", "location", "salary",
                    "score", "status", "outcome", "search_group",
                    "applied_at", "url", "intended_resume"])
        for r in rows:
            w.writerow(list(r))
    return out_path
