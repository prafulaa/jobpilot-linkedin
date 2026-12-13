"""Background action runner for the web UI.

Runs one bot action at a time in a worker thread (login / search / triage
/ apply / run_all), capturing prints into a live line buffer the
dashboard polls. Everything, including the interleaved run_all pipeline,
lives in core/runner_base.py; this file only describes LinkedIn."""

from li import applier, browser, outcomes, safety, search, storage, triage
from core.runner_base import RunnerBase, RunnerSite

ROOT = safety.ROOT

SITE = RunnerSite(
    label="LinkedIn",
    config_path=ROOT / "config.yaml",
    worker_path=ROOT / "li" / "worker.py",
    browser=browser,
    storage=storage,
    safety=safety,
    search=search,
    triage=triage,
    applier=applier,
    outcomes=outcomes,
    no_session_help=("No LinkedIn session -- save credentials in Settings "
                     "(Auto-login) or use the Log in button."),
    manual_login_help="2FA / captcha are yours",
    dry_run_hint="data/dry_run_*.png",
    default_workers=3,
)


class Runner(RunnerBase):
    def __init__(self):
        super().__init__(SITE)


runner = Runner()
