"""Parallel apply worker: an independent process that claims queued jobs
from the shared DB and applies them in its own TAB of the one shared bot
browser. All workers share the main session -- no extra browser windows,
no extra logins. The actual Submit clicks are serialized globally through
safety.submit_gate_wait(). The loop itself lives in core/worker_base.py."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from li import browser, safety, storage                # noqa: E402
from li.answers import load_answers                   # noqa: E402
from li.applier import _forensic, apply_job           # noqa: E402
from core.worker_base import (                        # noqa: E402
    WorkerSite,
    run_standalone_worker as _run_worker,
    worker_main,
)

SITE = WorkerSite(
    label="LinkedIn",
    config_path=ROOT / "config.yaml",
    browser=browser,
    storage=storage,
    safety=safety,
    apply_job=apply_job,
    forensic=_forensic,
    load_answers=load_answers,
)



def run_worker(wid: int, max_apps=None, dry_run=False):
    return _run_worker(SITE, wid, max_apps=max_apps, dry_run=dry_run)


if __name__ == "__main__":
    worker_main(SITE)
