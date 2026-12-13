"""Safety rails: kill switch, single-instance process lock, submit gate serialization,
human-like delays, and needed-answer harvesting.
"""
import errno
import os
import random
import csv
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, List, Optional


class DailyLimitHit(Exception):
    """Platform indicated the daily application cap was reached."""


class LockBusy(Exception):
    pass


def _open_lock(path: Path):
    """Acquire a byte lock released automatically when the process exits."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise LockBusy from exc
        raise
    return handle


@contextmanager
def _gate(path: Path, stop_file: Path, gap: float):
    while True:
        check_kill_switch(stop_file)
        try:
            handle = _open_lock(path.with_name(path.name + ".guard"))
        except LockBusy:
            time.sleep(0.1)
            continue
        with handle:
            try:
                remaining = gap - (time.time() - path.stat().st_mtime)
            except FileNotFoundError:
                remaining = 0
            if remaining <= 0:
                check_kill_switch(stop_file)
                path.touch()
                yield
                return
        time.sleep(min(0.2, remaining))


def submit_gate_wait(submit_gate: Path, stop_file: Path, log=None):
    """Hold the submit gate through the caller's submission operation."""
    return _gate(submit_gate, stop_file, random.uniform(4.5, 7.5))


def fetch_gate_wait(fetch_gate: Path, stop_file: Path, min_gap: float = 0.45):
    """Reserve a paced fetch slot across processes."""
    with _gate(fetch_gate, stop_file, min_gap):
        pass


def kill_switch_active(stop_file: Path) -> bool:
    return stop_file.exists()


def check_kill_switch(stop_file: Path):
    if kill_switch_active(stop_file):
        sys.exit(f"Kill switch active ({stop_file}). Delete that file to re-enable the bot.")


def effective_cap(cfg: dict, live_days_seen: int) -> int:
    """Daily submission cap with the documented warm-up ramp:
    day 1 = 5, day 2 = 10, then the configured daily_cap."""
    cap = int(cfg.get("safety", {}).get("daily_cap", 25))
    if live_days_seen >= 2:
        return cap
    return min(cap, 5 if live_days_seen == 0 else 10)


def micro():
    """Short human-like pause between individual UI actions."""
    time.sleep(random.uniform(0.7, 1.5))


def sleep_random(lo: float, hi: float, label: str = ""):
    """Sleep a random duration with countdown output."""
    end = time.time() + random.uniform(lo, hi)
    while True:
        remaining = int(end - time.time())
        if remaining <= 0:
            break
        print(f"    {label} waiting {remaining:>3}s   ", end="\r", flush=True)
        time.sleep(min(1.0, remaining))
    print(" " * 48, end="\r")


def inter_apply_delay(cfg: dict):
    s = cfg.get("safety", {})
    # 5s floor: a config typo can never turn into machine-gun submissions
    lo = max(5.0, float(s.get("delay_min_seconds", 15)))
    hi = max(lo + 1.0, float(s.get("delay_max_seconds", 45)))
    sleep_random(lo, hi, label="next application:")


def inter_page_delay():
    sleep_random(1.2, 2.5, label="page:")


def pid_alive(pid: int) -> bool:
    """Check the process ID without matching unrelated digits in tasklist."""
    if pid == os.getpid():
        return True
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW
        ).stdout or ""
        return any(len(row) > 1 and row[1] == str(pid)
                   for row in csv.reader(out.splitlines()))
    except Exception:
        return True


def lock_held_by_live_process(lock_file: Path) -> bool:
    try:
        pid = int(lock_file.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return False
    return pid_alive(pid)


_run_handles = {}


def worker_lock_path(run_lock: Path, worker_id: int) -> Path:
    return run_lock.with_name(f"{run_lock.name}.worker-{worker_id}.guard")


@contextmanager
def supervised_worker(run_lock: Path, worker_id: int, parent_pid: int):
    """Keep a lease while a worker can touch the queue or browser."""
    with _open_lock(worker_lock_path(run_lock, worker_id)):
        if (int(run_lock.read_text(encoding="utf-8").strip()) != parent_pid
                or not pid_alive(parent_pid)):
            sys.exit("Worker's run owner has exited")
        yield


def acquire_lock(lock_file: Path, lock_name: str = "run"):
    lock_file = lock_file.resolve()
    try:
        handle = _open_lock(lock_file.with_name(lock_file.name + ".guard"))
    except LockBusy:
        sys.exit(f"Another {lock_name} is active ({lock_file.name}).")
    try:
        # Respect a live process running an older version that only writes a PID.
        if lock_held_by_live_process(lock_file):
            try:
                # the owner may release between the check and this read:
                # a vanished/unreadable lock means free, not a crash
                pid = int(lock_file.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                pid = os.getpid()
            if pid != os.getpid():
                sys.exit(f"Another {lock_name} is active ({lock_file.name}, PID {pid}).")
        try:
            with ExitStack() as workers:
                for worker_id in range(1, 6):
                    workers.enter_context(_open_lock(worker_lock_path(lock_file, worker_id)))
                lock_file.write_text(str(os.getpid()), encoding="utf-8")
        except LockBusy:
            sys.exit(f"Previous {lock_name} workers are still exiting.")
    except BaseException:
        handle.close()
        raise
    _run_handles[lock_file] = handle


def release_lock(lock_file: Path):
    lock_file = lock_file.resolve()
    handle = _run_handles.pop(lock_file, None)
    if handle is not None:
        with handle:
            lock_file.unlink(missing_ok=True)


def log_needed_answer(
    answers_log: Path,
    job: Any,
    question: str,
    options: Optional[List[str]] = None
):
    opts = f"  options: {options}" if options else ""
    def g(key):
        try:
            return job[key]
        except Exception:
            return ""
    line = (f"{g('job_id')} | {g('title')} | {g('company')} | "
            f"Q: {question}{opts}\n")
    answers_log.parent.mkdir(parents=True, exist_ok=True)
    with open(answers_log, "a", encoding="utf-8") as f:
        f.write(line)
