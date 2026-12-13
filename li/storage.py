"""SQLite storage for LinkedIn bot: jobs table is the single source of truth, keyed on job_id."""
from pathlib import Path
from core.storage import (
    SCHEMA,
    applied_ids,
    applications_today,
    count_jobs,
    create_connection,
    cross_board_headers,
    export_csv as _core_export_csv,
    get_jobs,
    get_scoreable,
    job_headers,
    known_job_ids,
    has_event,
    live_days,
    local_day_bounds,
    log_event,
    mark,
    mark_many,
    outcome_stats,
    set_outcome,
    stats,
    today_utc,
    track_analytics,
    upsert_job,
    upsert_jobs,
    utcnow,
)

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DB_PATH = DATA / "jobs.db"
CSV_PATH = DATA / "applications.csv"


def connect():
    return create_connection(DB_PATH)


def export_csv(conn) -> Path:
    return _core_export_csv(conn, CSV_PATH)


__all__ = [
    "ROOT",
    "DATA",
    "DB_PATH",
    "CSV_PATH",
    "SCHEMA",
    "connect",
    "utcnow",
    "today_utc",
    "local_day_bounds",
    "upsert_job",
    "upsert_jobs",
    "known_job_ids",
    "count_jobs",
    "job_headers",
    "cross_board_headers",
    "get_jobs",
    "get_scoreable",
    "mark",
    "mark_many",
    "outcome_stats",
    "set_outcome",
    "log_event",
    "has_event",
    "applied_ids",
    "applications_today",
    "live_days",
    "stats",
    "track_analytics",
    "export_csv",
]
