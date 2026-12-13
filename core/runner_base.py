"""Shared background action runner for the web UI.

Runs one bot action at a time in a worker thread (login / search / triage
/ apply / run_all), capturing everything the CLI modules print into a
live line buffer the dashboard polls. Progress lines printed with \\r
(countdowns) are collapsed so the log stays readable.

li/runner.py and hs/runner.py used to be forks of this logic; they now
subclass RunnerBase and describe their site (modules, config file, worker
script, help texts) plus any site-specific run_all pipeline."""
import contextlib
import io
import os
import re
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


@dataclass
class RunnerSite:
    label: str                 # "LinkedIn" / "Handshake"
    config_path: Path
    worker_path: Path          # site worker script for parallel apply
    browser: object
    storage: object
    safety: object
    search: object
    triage: object
    applier: object
    no_session_help: str       # shown when no saved session
    manual_login_help: str     # shown while waiting for human 2FA/captcha
    dry_run_hint: str          # where the dry-run screenshots land
    default_workers: int = 1
    max_workers: int = 5
    outcomes: object = None           # site outcomes harvester (optional)


def page_alive(page) -> bool:
    """Is this tab still usable? (False once the window/connection died.)"""
    try:
        return not page.is_closed()
    except Exception:
        return False


class LineTee(io.TextIOBase):
    """stdout/stderr replacement that assembles \\r-updated lines and
    pushes finished lines into the runner's ring buffer."""

    def __init__(self, emit):
        super().__init__()
        self._emit = emit
        self._line = ""

    def writable(self):
        return True

    def write(self, s):
        if not s:
            return 0
        for part in re.split(r"([\r\n])", s):
            if part == "\n":
                text = self._line.strip()
                if text:
                    self._emit(text)
                self._line = ""
            elif part == "\r":
                self._line = ""      # progress update restarts the line
            else:
                self._line += part
        return len(s)

    def flush(self):
        pass


class _ThreadLocalMux(io.TextIOBase):
    """Route sys.stdout/stderr writes per thread while active, falling back
    to the underlying stream for threads that did not register a LineTee."""

    def __init__(self, fallback):
        super().__init__()
        self._fallback = fallback
        self._targets: dict[int, LineTee] = {}
        self._lock = threading.Lock()

    def set_target(self, tee: Optional[LineTee]):
        tid = threading.get_ident()
        with self._lock:
            if tee is None:
                self._targets.pop(tid, None)
            else:
                self._targets[tid] = tee

    def writable(self):
        return True

    def write(self, s):
        with self._lock:
            target = self._targets.get(threading.get_ident())
        if target is not None:
            return target.write(s)
        return self._fallback.write(s) if self._fallback else len(s)

    def flush(self):
        with self._lock:
            target = self._targets.get(threading.get_ident())
        if target is not None:
            target.flush()
        elif self._fallback:
            self._fallback.flush()


_IO_LOCK = threading.Lock()
_IO_DEPTH = 0
_IO_SAVED = None
_STDOUT_MUX = None
_STDERR_MUX = None


@contextlib.contextmanager
def _redirect_thread_io(tee: LineTee):
    """Refcounted per-thread stdout/stderr redirection safe for overlapping
    LinkedIn/Handshake/Indeed runner threads inside supervisor.py."""
    global _IO_DEPTH, _IO_SAVED, _STDOUT_MUX, _STDERR_MUX
    with _IO_LOCK:
        if _IO_DEPTH == 0:
            _IO_SAVED = (sys.stdout, sys.stderr)
            _STDOUT_MUX = _ThreadLocalMux(sys.stdout)
            _STDERR_MUX = _ThreadLocalMux(sys.stderr)
            sys.stdout = _STDOUT_MUX
            sys.stderr = _STDERR_MUX
        _IO_DEPTH += 1
        _STDOUT_MUX.set_target(tee)
        _STDERR_MUX.set_target(tee)
    try:
        yield
    finally:
        if _STDOUT_MUX is not None:
            _STDOUT_MUX.set_target(None)
        if _STDERR_MUX is not None:
            _STDERR_MUX.set_target(None)
        with _IO_LOCK:
            _IO_DEPTH -= 1
            if _IO_DEPTH == 0 and _IO_SAVED is not None:
                sys.stdout, sys.stderr = _IO_SAVED
                _IO_SAVED = None
                _STDOUT_MUX = None
                _STDERR_MUX = None


class RunnerBase:
    def __init__(self, site: RunnerSite):
        self.site = site
        self._lock = threading.Lock()
        self._control_lock = threading.RLock()
        self._thread = None
        self.action = None
        self.started_at = None
        self.finished_at = None
        self.error = None
        self.queued = None
        self.stop_requested = False
        self.lines = deque(maxlen=3000)
        self._seq = 0

    # ---------------- state ----------------
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def log(self, text: str):
        with self._lock:
            self._seq += 1
            self.lines.append({
                "seq": self._seq,
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "text": text[:500],
            })

    def logs_after(self, after_seq: int, limit: int = 400) -> list[dict]:
        with self._lock:
            return [l for l in self.lines if l["seq"] > after_seq][:limit]

    def logs_snapshot_after(self, after_seq: int, limit: int = 400) -> tuple[list[dict], int]:
        with self._lock:
            lines = [l for l in self.lines if l["seq"] > after_seq][:limit]
            return lines, self._seq

    def recent_lines(self, count: int = 6) -> list[dict]:
        with self._lock:
            return list(self.lines)[-count:]

    def clear_logs(self):
        with self._lock:
            self.lines.clear()

    # ---------------- control ----------------
    def start(self, action: str, opts: Optional[dict] = None) -> tuple[bool, str]:
        with self._control_lock:
            return self._start(action, dict(opts or {}))

    def _start(self, action: str, opts: dict) -> tuple[bool, str]:
        if self.running():
            if opts.get("scheduled_day"):
                return False, "Another action is already running"
            # scoring is DB-only: it can always run alongside anything
            if action == "triage":
                threading.Thread(target=self._bg_triage, daemon=True,
                                 name="bg-triage").start()
                return True, "scoring now (running alongside)"
            # apply/search clicks during a browser action queue themselves
            if self.queued is None and self.action in ("search", "apply",
                                                       "run_all"):
                self.queued = (action, dict(opts or {}))
                return True, (f"queued -- starts as soon as {self.action} "
                              "finishes (scoring runs meanwhile)")
            return False, (f"An action is already running: {self.action}.")
        self.queued = None
        self.action = action
        self.started_at = time.time()
        self.finished_at = None
        self.error = None
        self.log(f"== {action} started ==")
        self._thread = threading.Thread(target=self._run, args=(action, opts),
                                        daemon=True, name=f"bot-{action}")
        self._thread.start()
        return True, "started"

    def _bg_triage(self):
        """Concurrent scoring pass (DB-only; safe beside a browser run)."""
        try:
            cfg = self._load_cfg()
            with contextlib.closing(self.site.storage.connect()) as conn:
                out = self.site.triage.run(conn, cfg)
            self.log(f"background triage: {out}")
        except Exception as e:
            self.log(f"background triage ERROR: {e}")

    def _load_cfg(self) -> dict:
        from core.career_review import load_for_run
        return load_for_run(self.site.config_path)

    def _run(self, action: str, opts: dict):
        tee = LineTee(self.log)
        with _redirect_thread_io(tee):
            try:
                self._execute(action, opts)
            except SystemExit as e:            # kill switch / lock refusal
                self.log(f"== {action} stopped: {e} ==")
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
                self.log(f"== {action} ERROR: {self.error} ==")
            else:
                self.log(f"== {action} finished ==")
        self.finished_at = time.time()
        # end-of-run ping: toast/email/telegram, quiet unless something
        # is worth a look (submitted something, parked, walled, errored)
        try:
            from core import notify
            cfg = self._load_cfg()
            if notify.enabled(cfg):
                conn = self.site.storage.connect()
                try:
                    events = notify.events_since(conn, self.started_at)
                finally:
                    conn.close()
                notify.summarize_run(self.site.label, action, events,
                                     error=self.error, cfg=cfg,
                                     log=self.log)
        except Exception as e:
            # channel failures are already logged inside notify; this
            # catch guards config/storage problems -- say so instead of
            # dying silently (the user relies on these pings)
            try:
                self.log(f"end-of-run notify skipped: {str(e)[:80]}")
            except Exception:
                pass
        with self._control_lock:
            if self.stop_requested:
                stop_file = self.site.safety.STOP_FILE
                try:
                    if stop_file.read_text(encoding="utf-8") == "stop current run\n":
                        stop_file.unlink(missing_ok=True)
                except Exception:
                    # ANY failure here (permissions, encoding, a race
                    # with another process) must not kill the finishing
                    # thread before self._thread is cleared -- that
                    # would wedge running() True forever
                    pass
                self.stop_requested = False
                self.queued = None
                self.log("STOP auto-disarmed (run ended)")
            queued = self.queued
            self.queued = None
            # The finishing thread is still alive here. Clear it before
            # starting the next action, otherwise start() requeues it forever.
            self._thread = None
            if queued and not self.site.safety.kill_switch_active():
                nxt, opts2 = queued
                self.log(f"starting queued action: {nxt}")
                self._start(nxt, opts2)

    def request_stop(self) -> bool:
        with self._control_lock:
            self.queued = None
            if not self.running():
                return False
            if self.site.safety.kill_switch_active():
                return True
            self.site.safety.STOP_FILE.parent.mkdir(parents=True, exist_ok=True)
            self.site.safety.STOP_FILE.write_text("stop current run\n", encoding="utf-8")
            self.stop_requested = True
            return True

    # ---------------- actions ----------------
    def _interleave_enabled(self, cfg: dict) -> bool:
        return ((cfg.get("automation") or {}).get("pipeline")
                or "interleaved") == "interleaved"

    def _throttle_hold(self) -> int:
        """Minutes left on a site's search-throttle hold (0 = clear/no hook)."""
        remaining = getattr(self.site.safety, "search_block_remaining", None)
        try:
            return int(remaining()) if callable(remaining) else 0
        except (TypeError, ValueError):
            return 0

    def _run_all_interleaved(self, conn, cfg: dict, opts: dict):
        """INTERLEAVED PIPELINE (default): applications start flowing
        while later sources are still being harvested -- chunked search
        -> triage -> capped apply per chunk, ONE shared browser session
        (the login is verified once), then a final full sweep. Opt out
        with automation.pipeline: sequential.

        The caller (_execute) already holds the run lock -- this method
        must NOT re-acquire it (a process always sees its own live PID in
        the lock file, so a second acquire can only ever self-deadlock:
        that exact bug made every supervisor run_all die instantly with
        'data/.lock is held')."""
        browser = self.site.browser
        try:
            srcs = self.site.search.sources_list(cfg)
            CHUNK = 3
            pw, ctx, page = browser.open_session()
            try:
                if not browser.ensure_logged_in(page, log=self.log,
                                                challenge_wait=120):
                    self.log(self.site.no_session_help)
                    return
                for i in range(0, len(srcs), CHUNK):
                    self.site.safety.check_kill_switch()
                    if not page_alive(page):
                        self.log("browser window was closed -- reopening")
                        browser.close_session(pw, ctx)
                        pw, ctx, page = browser.open_session()
                        if not browser.ensure_logged_in(page, log=self.log,
                                                        challenge_wait=120):
                            return
                    chunk = srcs[i:i + CHUNK]
                    self.log(f"pipeline: sources {i + 1}-"
                             f"{min(i + CHUNK, len(srcs))} of {len(srcs)}")
                    self.site.search.run(conn, page, cfg, sources=chunk)
                    self.site.storage.log_event(conn, "search_done", None,
                                                "")
                    hold = self._throttle_hold()
                    if hold:
                        self.log(f"pipeline: search throttled ({hold} min "
                                 "hold) -- stopping this run's sweep and "
                                 "apply; retrying into a block only "
                                 "extends it")
                        return
                    out = self.site.triage.run(conn, cfg)
                    self.log(f"pipeline triage: {out}")
                    if self._apply_stopped(conn, opts["run_id"]):
                        continue
                    used = conn.execute(
                        "SELECT COUNT(*) FROM events WHERE kind='apply_attempt' AND detail=?",
                        (opts["run_id"],)).fetchone()[0]
                    if opts.get("max") is not None and used >= opts["max"]:
                        continue
                    if not self.site.storage.count_jobs(conn, "queued"):
                        continue
                    chunk_max = used + 10
                    if opts.get("max") is not None:
                        chunk_max = min(chunk_max, opts["max"])
                    self._apply_dispatch(conn, cfg, {**opts, "max": chunk_max},
                                         page=page)
            finally:
                browser.close_session(pw, ctx)   # detach; window stays
            # final sweep on anything left queued (unless apply halted
            # or the per-run max is already spent -- the chunks above
            # honor it, the sweep used to dispatch regardless)
            if not self._apply_stopped(conn, opts["run_id"]):
                out = self.site.triage.run(conn, cfg)
                self.log(f"final triage: {out}")
                used = conn.execute(
                    "SELECT COUNT(*) FROM events WHERE kind='apply_attempt' AND detail=?",
                    (opts["run_id"],)).fetchone()[0]
                if opts.get("max") is not None and used >= opts["max"]:
                    self.log(f"apply budget spent ({used}/{opts['max']}) "
                             "-- final sweep skipped")
                elif self.site.storage.count_jobs(conn, "queued"):
                    self._apply_dispatch(conn, cfg, opts)
        finally:
            pass  # The caller owns the connection and the run lock.

    def _execute(self, action: str, opts: dict):
        cfg = self._load_cfg()
        opts = dict(opts or {})
        opts["run_id"] = uuid.uuid4().hex
        opts["dry_run"] = bool(opts.get("dry_run") or
                               cfg["safety"].get("first_run_dry_run", True))
        if opts.get("max") is None and opts["dry_run"]:
            opts["max"] = 15
        lock_name = self.site.safety.LOCK_FILE.name

        if action in ("login", "check_login"):
            if not self._try_lock():
                raise SystemExit(f"data/{lock_name} is held (another run "
                                 "is active)")
            try:
                return self._act_login() if action == "login" \
                    else self._act_check_login()
            finally:
                self.site.safety.release_lock()
        if not self._try_lock():
            raise SystemExit(f"data/{lock_name} is held (another run "
                             "is active)")
        from core.storage import finish_run, start_run

        conn = None
        recorded = False
        final_status, error = "finished", None
        try:
            conn = self.site.storage.connect()
            if action in ("search", "run_all") and cfg.get("search", {}).get("use_market_queries"):
                from core.career_review import load_for_run
                cfg = load_for_run(self.site.config_path, refresh=True)
            scheduled_day = opts.get("scheduled_day")
            if scheduled_day:
                from core.storage import scheduled_today
                self.site.safety.check_kill_switch()
                if scheduled_day != datetime.now().date().isoformat():
                    raise SystemExit("Daily run request expired")
                if scheduled_today(conn, self.site.label, scheduled_day):
                    raise SystemExit("Daily run already accepted")
                self.site.storage.log_event(conn, "scheduled_run", detail=scheduled_day)
            start_run(conn, opts["run_id"], action, opts["dry_run"], opts.get("max"))
            recorded = True
            if action in ("apply", "run_all"):
                from core.storage import recover_interrupted_claims
                recovered = recover_interrupted_claims(conn)
                if recovered:
                    self.log(f"recovered {recovered} interrupted job(s)")
            if action == "run_all" and self._interleave_enabled(cfg):
                self._run_all_interleaved(conn, cfg, opts)
            elif action == "triage":
                out = self.site.triage.run(conn, cfg)
                self.log(f"triage result: {out}")
                self.site.triage.print_queue(conn)
            elif action == "outcomes":
                if self.site.outcomes is None:
                    raise ValueError("no outcomes harvester for this site")
                def do(page):
                    out = self.site.outcomes.harvest(page, conn,
                                                     log=self.log)
                    self.log(f"outcomes result: {out}")
                    self.site.outcomes.report(conn, log=self.log)
                self._require_login_and(do)
            elif action in ("search", "apply", "run_all"):
                if action in ("search", "run_all"):
                    self._require_login_and(
                        lambda page: self.site.search.run(conn, page, cfg))
                    self.site.storage.log_event(conn, "search_done", None, "")
                    # score immediately: a search must always end with a
                    # full apply queue (the #1 cause of "not applying")
                    out = self.site.triage.run(conn, cfg)
                    self.log(f"triage result: {out}")
                    self.site.triage.print_queue(conn)
                if action in ("apply", "run_all"):
                    hold = self._throttle_hold()
                    if hold:
                        self.log(f"apply skipped: {self.site.label} search "
                                 f"throttle hold active ({hold} min left)")
                    else:
                        self._apply_dispatch(conn, cfg, opts)
            else:
                raise ValueError(f"unknown action: {action}")
        except SystemExit as exc:
            final_status, error = "stopped", str(exc)
            raise
        except Exception as exc:
            final_status, error = "failed", f"{type(exc).__name__}: {exc}"
            raise
        finally:
            try:
                if conn is not None:
                    try:
                        if recorded:
                            finish_run(conn, opts["run_id"], final_status, error)
                    finally:
                        conn.close()
            finally:
                self.site.safety.release_lock()

    @staticmethod
    def _apply_stopped(conn, run_id: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM events WHERE kind='apply_run_stopped' "
            "AND detail=? LIMIT 1", (run_id,)).fetchone() is not None

    def _apply_dispatch(self, conn, cfg, opts: dict, page=None):
        workers = int((cfg.get("apply") or {}).get("workers",
                                                   self.site.default_workers))
        if workers > 1:
            self._act_apply_parallel(conn, cfg, opts)
        else:
            self._act_apply(conn, cfg, opts, page=page)

    def _spawn_and_wait(self, cmds: list, tag: str = "w",
                        stall_minutes: float = 10):
        """Spawn hidden worker processes (no CMD popup) and pump their
        stdout lines into the dashboard log until they all exit.

        Stall watchdog: a wedged worker (a Playwright call stuck on a
        hung browser tab never returns and never prints) used to keep the
        runner 'running' FOREVER -- the dashboard showed no Run button
        and only a manual process kill freed it. If no worker prints for
        stall_minutes, the workers are killed; their claimed jobs are
        requeued by the caller. The forced kill makes the worker exit
        nonzero, so the run is REPORTED as failed-with-recovery -- by
        design: a watchdog kill is a real anomaly worth a dashboard
        signal, not a silent 'clean' end."""
        import subprocess
        procs = []
        threads = []
        last_line = {}
        stalled = set()

        def pump(process):
            for line in process.stdout:
                if line.strip():
                    last_line[process] = time.monotonic()
                    self.log(line.rstrip())

        try:
            for command in cmds:
                process = subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True, errors="replace",
                    cwd=str(self.site.config_path.parent), bufsize=1,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                procs.append(process)
                last_line[process] = time.monotonic()
                thread = threading.Thread(target=pump, args=(process,), daemon=True)
                thread.start()
                threads.append(thread)
            while any(process.poll() is None for process in procs):
                for index, process in enumerate(procs, 1):
                    if (process.poll() is None and process not in stalled
                            and time.monotonic() - last_line[process] > stall_minutes * 60):
                        self.log(f"{tag}{index} silent for {stall_minutes} min -- "
                                 "killing wedged worker")
                        process.kill()
                        stalled.add(process)
                time.sleep(0.2)
        finally:
            for process in procs:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=10)
            for thread in threads:
                thread.join(timeout=5)
            for process in procs:
                process.stdin.close()
                process.stdout.close()
        failures = [f"{tag}{i}: {p.returncode}"
                    for i, p in enumerate(procs, 1) if p.returncode]
        if failures:
            self.log(f"Worker failures ({', '.join(failures)})")
        return failures

    def _act_apply_parallel(self, conn, cfg, opts: dict):
        """Spawn N independent worker processes, each driving its own tab
        of the ONE shared browser, all claiming from the shared queue.
        Submits are serialized by the global submit gate."""
        import sys as _sys
        site = self.site
        n = min(max(int((cfg.get("apply") or {}).get("workers",
                                                     site.default_workers)), 1),
                site.max_workers)
        if not (cfg.get("browser") or {}).get("use_real_chrome") and n > 1:
            # bot-profile mode can't share one browser across processes
            self.log("parallel workers need real-Chrome mode -> single worker")
            return self._act_apply(conn, cfg, opts)
        queued = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0]
        if queued < 4:
            n = 1
        self.log(f"parallel apply: {n} worker(s), {queued} queued"
                 + (" [DRY RUN]" if opts.get("dry_run") else ""))
        dry = "1" if (opts.get("dry_run") or
                       cfg["safety"].get("first_run_dry_run", True)) else "0"
        mx = str(int(opts.get("max") or 0))
        run_id = opts.get("run_id") or uuid.uuid4().hex
        try:
            failures = self._spawn_and_wait(
                [[_sys.executable, "-u", str(site.worker_path),
                  str(i + 1), dry, mx, run_id, str(os.getpid())] for i in range(n)])
        finally:
            from core.storage import recover_interrupted_claims
            recovered = recover_interrupted_claims(conn)
            if recovered:
                self.log(f"recovered {recovered} interrupted job(s)")
        if failures:
            raise RuntimeError(f"Parallel apply ended with worker failures: {', '.join(failures)}")
        self.log("parallel apply finished")

    def _act_apply(self, conn, cfg, opts: dict, page=None):
        dry = bool(opts.get("dry_run", False))
        forced = bool(cfg.get("safety", {}).get("first_run_dry_run", True))
        if not dry and forced:
            dry = True
            self.log(f"safety.first_run_dry_run=true -> forcing DRY RUN. "
                     f"Review {self.site.dry_run_hint}, then disable it in "
                     f"Settings.")
        elif dry:
            self.log("dry run requested: forms filled, nothing submitted")

        def do(p):
            out = self.site.applier.run(conn, p, cfg, dry_run=dry,
                                        max_apps=opts.get("max"),
                                        run_id=opts.get("run_id"))
            self.log(f"apply result: {out}")

        if page is not None and page_alive(page):
            do(page)
        else:
            self._require_login_and(do)

    def _act_login(self):
        browser = self.site.browser
        pw, ctx, page = browser.open_session()
        try:
            if browser.is_logged_in(page):
                self.log("Already logged in.")
                return
            if browser.ensure_logged_in(page, log=self.log, challenge_wait=300):
                self.log("Logged in -- session saved.")
                return
            self.log("Automatic login unavailable. Log in manually in the open")
            self.log(f"browser window ({self.site.manual_login_help}). "
                     "Waiting up to 5 minutes...")
            deadline = time.time() + 300
            while time.time() < deadline:
                page.wait_for_timeout(5000)
                if browser.url_looks_logged_in(page) \
                        and browser.is_logged_in(page):
                    self.log("Login verified -- session saved.")
                    return
            self.log("Timed out waiting for login. Try again.")
        finally:
            browser.close_session(pw, ctx)

    def _act_check_login(self):
        browser = self.site.browser
        pw, ctx, page = browser.open_session()
        try:
            ok = browser.is_logged_in(page)
            self.log(f"Logged in: {'YES' if ok else 'NO'}")
        finally:
            browser.close_session(pw, ctx)

    def _require_login_and(self, fn):
        browser = self.site.browser
        pw, ctx, page = browser.open_session()
        try:
            if not browser.ensure_logged_in(page, log=self.log,
                                            challenge_wait=120):
                self.log(self.site.no_session_help)
                return
            fn(page)
        finally:
            browser.close_session(pw, ctx)

    def _try_lock(self) -> bool:
        try:
            self.site.safety.acquire_lock()
        except SystemExit:
            return False
        return True
