"""Local web dashboard for the LinkedIn job bot.

Run:  python webapp.py   (or `python main.py ui`)  ->  http://127.0.0.1:8637
Binds to 127.0.0.1 only; everything stays on this machine. All routes
come from core/webapp_base.py; this file holds LinkedIn's specifics.
"""
from pathlib import Path

from core.webapp_base import DashboardSite, make_app, serve
from li import answers as answers_mod
from li import browser, safety, storage
from li import secrets as secrets_mod
from li.runner import runner

ROOT = Path(__file__).resolve().parent
PORT = 8637


def _validate_config(data: dict):
    """LinkedIn-specific config clamps (shared ones live in the base)."""
    s = data["search"]
    s["easy_apply_only"] = bool(s.get("easy_apply_only", True))
    s["fast_mode"] = bool(s.get("fast_mode", True))
    s.pop("workers", None)   # obsolete: search runs one paced stream
    s["experience_levels"] = sorted({
        int(x) for x in (s.get("experience_levels") or [])
        if str(x).strip().isdigit() and 1 <= int(x) <= 6})
    s.setdefault("sort_by", "recent")


def _check_email(user: str):
    if "@" not in user:
        return "that does not look like an email address"
    return None


SITE = DashboardSite(
    label="LinkedIn",
    port=PORT,
    static_folder="web",
    config_name="config.yaml",
    config_header=("# LinkedIn Job Bot configuration (edited from the "
                   "dashboard; comments from the original file are not "
                   "preserved).\n"),
    browser=browser,
    storage=storage,
    safety=safety,
    answers_mod=answers_mod,
    secrets_mod=secrets_mod,
    runner=runner,
    outcomes_mod=None,          # li.outcomes is wired via the runner
    profile_dir=ROOT / "data" / "browser_profile",
    export_name="applications.csv",
    resume_basename="resume",
    secret_user_field="email",
    default_run_hour=9,
    validate_config=_validate_config,
    check_secret_user=_check_email,
)

app = make_app(SITE)


if __name__ == "__main__":
    serve(SITE, app)
