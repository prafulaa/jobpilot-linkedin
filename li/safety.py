"""Safety rails for the LinkedIn bot: kill switch, single-instance lock,
daily cap, human-like randomized delays."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from core.safety import (
    DailyLimitHit,
    acquire_lock as _core_acquire_lock,
    check_kill_switch as _core_check_kill_switch,
    effective_cap,
    fetch_gate_wait as _core_fetch_gate_wait,
    inter_apply_delay,
    inter_page_delay,
    kill_switch_active as _core_kill_switch_active,
    lock_held_by_live_process as _core_lock_held_by_live_process,
    log_needed_answer as _core_log_needed_answer,
    micro,
    pid_alive,
    release_lock as _core_release_lock,
    sleep_random,
    submit_gate_wait as _core_submit_gate_wait,
)

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
STOP_FILE = DATA / "STOP"
LOCK_FILE = DATA / ".lock"
ANSWERS_LOG = DATA / "answers_needed.log"
SUBMIT_GATE = DATA / "submit.lock"
FETCH_GATE = DATA / "fetch.lock"
SEARCH_BLOCK_FILE = DATA / "search_block.json"


def note_search_block() -> str:
    """Record (or extend) a LinkedIn search throttle hold. Consecutive
    holds escalate 3h -> 6h -> 9h -> 12h so repeated retries into a block
    only make the account wait longer. Returns the new 'until' stamp."""
    now = datetime.now(timezone.utc)
    prev, active, prior_streak = {}, False, 0
    try:
        if SEARCH_BLOCK_FILE.exists():
            prev = json.loads(SEARCH_BLOCK_FILE.read_text(encoding="utf-8"))
        if not isinstance(prev, dict):
            prev = {}
        active = datetime.fromisoformat(str(prev.get("until", ""))) > now
        prior_streak = int(prev.get("streak", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        prev, active, prior_streak = {}, False, 0
    streak = prior_streak + 1 if active else 1
    until = (now + timedelta(hours=min(12, 3 * streak))).isoformat()
    try:
        SEARCH_BLOCK_FILE.write_text(
            json.dumps({"until": until, "streak": streak}), encoding="utf-8")
    except OSError:
        pass
    return until


def search_block_remaining() -> int:
    """Minutes left on the throttle hold; 0 when clear."""
    try:
        if not SEARCH_BLOCK_FILE.exists():
            return 0
        data = json.loads(SEARCH_BLOCK_FILE.read_text(encoding="utf-8"))
        left = (datetime.fromisoformat(data["until"])
                - datetime.now(timezone.utc)).total_seconds() // 60
        return max(0, int(left))
    except (OSError, ValueError, TypeError, KeyError):
        return 0


def clear_search_block():
    """A clean, unthrottled sweep proves the hold is stale."""
    try:
        SEARCH_BLOCK_FILE.unlink()
    except OSError:
        pass


def submit_gate_wait(log=None):
    return _core_submit_gate_wait(SUBMIT_GATE, STOP_FILE, log=log)


def fetch_gate_wait(min_gap: float = 0.45):
    return _core_fetch_gate_wait(FETCH_GATE, STOP_FILE, min_gap=min_gap)


def kill_switch_active() -> bool:
    return _core_kill_switch_active(STOP_FILE)


def check_kill_switch():
    return _core_check_kill_switch(STOP_FILE)


def lock_held_by_live_process() -> bool:
    return _core_lock_held_by_live_process(LOCK_FILE)


def acquire_lock():
    return _core_acquire_lock(LOCK_FILE, lock_name="LinkedIn run")


def release_lock():
    return _core_release_lock(LOCK_FILE)


def log_needed_answer(job, question: str, options: list[str] | None = None):
    return _core_log_needed_answer(ANSWERS_LOG, job, question, options=options)


__all__ = [
    "ROOT",
    "DATA",
    "STOP_FILE",
    "LOCK_FILE",
    "ANSWERS_LOG",
    "SUBMIT_GATE",
    "FETCH_GATE",
    "DailyLimitHit",
    "submit_gate_wait",
    "fetch_gate_wait",
    "kill_switch_active",
    "check_kill_switch",
    "effective_cap",
    "micro",
    "sleep_random",
    "inter_apply_delay",
    "inter_page_delay",
    "pid_alive",
    "lock_held_by_live_process",
    "acquire_lock",
    "release_lock",
    "log_needed_answer",
]
