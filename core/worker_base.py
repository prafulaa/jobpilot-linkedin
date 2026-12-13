"""Shared parallel-apply worker.

An independent process that claims queued jobs from the shared DB and
applies them in its own TAB of the site's shared browser. All workers
share the main session -- no extra browser windows, no extra logins. The
actual Submit clicks are serialized globally through
safety.submit_gate_wait().

li/worker.py and hs/worker.py used to be verbatim copies of this logic;
they now just describe their site (browser module, storage, config file)
and delegate here."""
import sys
import os
import random
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from core.form_engine import NeedsAnswers, SkipJob
from core.safety import DailyLimitHit, supervised_worker
from core.storage import (SubmissionUncertain, daily_cap_reached,
                          hold_for_review, requeue, release_claim,
                          submission_intent_recorded,
                          claim_job as claim)


def _is_page_load_error(msg: str) -> bool:
    """Did the job page itself refuse to load (HTTP/net-level error or a
    goto timeout)? These are transient -- usually the same IP-level
    throttle that walls the search -- so the job must go BACK to the
    queue, not to 'failed'. Form/element errors fail here and keep the
    old 'unexpected' handling."""
    m = msg or ""
    return "net::ERR_" in m or m.startswith("Page.goto")


def _no_job_reason(conn, run_id: str, budget: Optional[int], cap: int,
                   dry_run: bool) -> str:
    """Why did claim() come up empty? The old one-size message read like
    an empty queue even when a submission was waiting for review."""
    if conn.execute("SELECT 1 FROM events WHERE kind='apply_run_stopped' "
                    "AND detail=? LIMIT 1", (run_id,)).fetchone():
        return ("apply run halted -- a submission needs review or a stop "
                "was requested")
    if budget is not None and conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind='apply_attempt' "
            "AND detail=?", (run_id,)).fetchone()[0] >= budget:
        return f"per-run application budget reached ({budget})"
    if not dry_run and daily_cap_reached(conn, cap):
        return "daily application cap reached"
    return "queue has no eligible job"


@dataclass
class WorkerSite:
    label: str                    # "LinkedIn" / "Handshake"
    config_path: Path
    browser: object               # site browser module (new_tab/close_session/ensure_logged_in)
    storage: object               # site storage module (connect/mark/...)
    safety: object                # core safety (re-exported by the site)
    apply_job: Callable
    forensic: Callable
    load_answers: Callable


def ensure_login_retry(browser, page, say, attempts: int = 2,
                       challenge_wait: int = 90) -> bool:
    """Hardened session check: the login page is heavy and a tab under
    contention (3 workers sharing one Chrome) can time out on it -- an
    unguarded TimeoutError here used to kill the whole worker at startup.
    Retry once after a pause; False means give up (worker exits cleanly,
    queue stays intact)."""
    for attempt in range(1, attempts + 1):
        try:
            return browser.ensure_logged_in(page, log=say,
                                            challenge_wait=challenge_wait)
        except Exception as e:
            last = attempt == attempts
            say(f"login check failed ({type(e).__name__}: "
                f"{str(e)[:70]})"
                + ("" if last else " -- retrying in 15s"))
            if not last:
                time.sleep(15)
    return False


def run_worker(site: WorkerSite, wid: int, max_apps: Optional[int] = None,
               dry_run: bool = False, run_id: Optional[str] = None):
    from core import config
    cfg = config.load(site.config_path)
    storage, safety, browser = site.storage, site.safety, site.browser
    conn = storage.connect()
    dry_run = bool(dry_run or cfg["safety"].get("first_run_dry_run", True))
    run_id = run_id or uuid.uuid4().hex
    budget = max_apps if max_apps is not None else (15 if dry_run else None)
    counters = {"attempted": 0, "submitted": 0, "dry_run": 0, "failed": 0, "parked": 0,
                "manual": 0, "skipped": 0}

    reopens = 0
    consecutive_nab = 0   # no-apply-button streak: throttle signal
    consecutive_modal = 0  # form-open failures: soft-block signal
    consecutive_loaderr = 0  # page-refused-to-load streak: IP throttle
    nab_ids = []           # jobs eaten by a throttle streak (requeued)
    pw = ctx = page = None

    def say(msg):
        print(f"[w{wid}] {msg}")

    try:
        try:
            answers = site.load_answers()
        except Exception as e:
            # a broken bank must degrade to "everything parks", not a
            # dead worker with a raw traceback
            say(f"answer bank failed to load ({str(e)[:60]}) -- every "
                "question will park")
            answers = []
        cap = safety.effective_cap(cfg, storage.live_days(conn, include_today=False))
        pw, ctx, page = browser.new_tab()
        if not ensure_login_retry(browser, page, say):
            say("no session -- exiting")
            return counters
        while not safety.kill_switch_active():
            job = claim(conn, run_id=run_id, max_apps=budget,
                        daily_cap=None if dry_run else cap)
            if job is None:
                say(_no_job_reason(conn, run_id, budget, cap, dry_run))
                break
            counters["attempted"] += 1
            say(f"-> {(job['title'] or '?')[:46]} @ {job['company']}")
            fast_exit = False    # already-applied/closed need no pacing
            try:
                result = site.apply_job(page, cfg, job, answers,
                                        dry_run=dry_run, conn=conn)
                consecutive_loaderr = 0   # the page loaded: no throttle
                fast_exit = result in ("already_applied", "closed")
                if result != "no_apply_button":
                    consecutive_nab = 0   # parity with the serial loops:
                    nab_ids.clear()       # any other outcome breaks the
                                          # streak; earlier casualties are
                                          # not this one's -- never requeue
                                          # them twice
                if result != "modal_failed":
                    consecutive_modal = 0
                if result == "submitted":
                    # count BEFORE the bookkeeping writes: if one of them
                    # raises, the counters must not under-report
                    counters["submitted"] += 1
                    say(f"SUBMITTED ({counters['submitted']} by this worker)")
                    storage.mark(conn, job["job_id"], "applied")
                    storage.log_event(conn, "applied", job["job_id"],
                                      job["title"] or "")
                    safety.inter_apply_delay(cfg)
                elif result == "dry_run":
                    storage.log_event(conn, "dry_run", job["job_id"],
                                      job["title"] or "")
                    say("dry-run: form filled, nothing submitted")
                    counters["dry_run"] += 1
                elif result == "already_applied":
                    storage.mark(conn, job["job_id"], "applied",
                                 error=f"already applied (seen on "
                                       f"{site.label})")
                elif result == "closed":
                    storage.mark(conn, job["job_id"], "skipped",
                                 error="no longer accepting applications")
                    counters["skipped"] += 1
                elif result == "session_lost":
                    # login wall: every further job would fail the same
                    # way -- stop now, keep the queue intact
                    storage.mark(conn, job["job_id"], "manual",
                                 error="session lost (login wall) -- "
                                       "log in, then retry")
                    say("session lost (login wall) -- halting worker "
                        "(queue preserved)")
                    storage.log_event(conn, "apply_run_stopped", detail=run_id)
                    break
                elif result == "captcha_blocked":
                    storage.mark(conn, job["job_id"], "manual",
                                 error="captcha wall -- one-click apply "
                                       "needed")
                    site.forensic(job, "open", "captcha wall")
                    counters["manual"] += 1
                    say("captcha wall -- parked (retryable)")
                elif result == "manual_review":
                    # site routed this job to the human (search-and-rank
                    # adapters): keep it visible with its score
                    storage.mark(conn, job["job_id"], "manual",
                                 error="review & apply manually")
                    counters["manual"] += 1
                    say("routed to manual review")
                elif result == "external":
                    # external ATS: route to the human like the serial
                    # appliers do -- a terminal skip hides the job
                    storage.mark(conn, job["job_id"], "manual",
                                 error="external application (company site)")
                    counters["manual"] += 1
                    say("external posting -- moved to the Manual queue")
                elif result == "no_apply_button":
                    # the site hides the Apply button when the account is
                    # throttled: stop burning the queue, and give the
                    # streak's jobs back (they are transient casualties)
                    storage.mark(conn, job["job_id"], "skipped", error=result)
                    counters["skipped"] += 1
                    say("skipped (no apply button)")
                    consecutive_nab += 1
                    nab_ids.append(job["job_id"])
                    if consecutive_nab >= 5:
                        for jid in nab_ids:
                            requeue(conn, jid,
                                    "apply button hidden (throttled) "
                                    "-- requeued")
                        counters["skipped"] -= len(nab_ids)
                        say("5 in a row without an Apply button -- "
                            "halting worker (queue preserved)")
                        storage.log_event(conn, "apply_run_stopped", detail=run_id)
                        break
                else:  # modal_failed
                    storage.mark(conn, job["job_id"], "skipped", error=result)
                    counters["skipped"] += 1
                    say(f"skipped ({result})")
                    # a soft block makes every following open fail too:
                    # mirror the serial appliers and halt after 3
                    consecutive_modal += 1
                    if consecutive_modal >= 3:
                        requeue(conn, job["job_id"],
                                "form did not open -- requeued")
                        counters["skipped"] -= 1
                        say("3 in a row form-open failures -- halting "
                            "worker (queue preserved)")
                        storage.log_event(conn, "apply_run_stopped", detail=run_id)
                        break
            except SubmissionUncertain as exc:
                say(f"submission needs review: {exc}")
                # a form that closed before Submit was clicked is held
                # for review too: release_claim would hand it straight
                # back to the queue, first in line to stop the next run
                hold_for_review(conn, job["job_id"], str(exc))
                storage.log_event(conn, "apply_run_stopped", detail=run_id)
                break
            except DailyLimitHit as e:
                storage.log_event(conn, "daily_limit", job["job_id"], str(e)[:200])
                storage.log_event(conn, "apply_run_stopped", detail=run_id)
                say(f"daily limit reached: {e}")
                break
            except NeedsAnswers as e:
                consecutive_loaderr = 0   # the form RENDERED: no throttle
                consecutive_nab = 0       # a parked question is not a
                nab_ids.clear()           # throttle signal either
                consecutive_modal = 0     # the form opened fine
                counters["parked"] += 1
                safety.log_needed_answer(job, str(e))
                site.forensic(job, "question", str(e))
                for extra in getattr(e, "harvest", []) or []:
                    if extra and extra not in str(e):
                        safety.log_needed_answer(job, f"(also on form) {extra}")
                storage.mark(conn, job["job_id"], "needs_answers",
                             error=str(e)[:300])
                storage.log_event(conn, "needs_answers", job["job_id"],
                                  str(e)[:120])
                say(f"needs answer: {str(e)[:70]}")
            except SkipJob as e:
                consecutive_loaderr = 0     # the form rendered: no throttle
                counters["failed"] += 1
                site.forensic(job, "form", str(e))
                for extra in getattr(e, "harvest", []) or []:
                    if extra and extra not in str(e):
                        safety.log_needed_answer(job, f"(from failed form) "
                                                     f"{extra}")
                storage.mark(conn, job["job_id"], "failed",
                             error=str(e)[:300])
                say(f"failed: {str(e)[:70]}")
            except Exception as e:
                msg = str(e)
                if submission_intent_recorded(conn, job["job_id"]):
                    # the submission intent was recorded (status
                    # 'submitting') but something afterwards raised -- the
                    # platform may have ACCEPTED. Exactly the
                    # SubmissionUncertain handling: review, never 'failed'
                    # (the dashboard re-queues failed rows for a second
                    # submission) and never a requeue.
                    storage.mark(conn, job["job_id"], "uncertain",
                                 error="Check the platform application "
                                       "history before retrying")
                    say("error after submit intent -- job parked as "
                        "uncertain (needs review)")
                    storage.log_event(conn, "apply_run_stopped", detail=run_id)
                    break
                elif _is_page_load_error(msg):
                    # LinkedIn refused the page load itself (429/999 or a
                    # goto timeout): transient, job goes back to the
                    # queue. Three in a row = the IP-level throttle that
                    # walls search -- arm the hold and stop for today
                    # instead of burning the queue into error pages.
                    consecutive_loaderr += 1
                    requeue(conn, job["job_id"],
                            "page load refused (throttled) -- requeued")
                    say(f"page refused to load ({msg[:60]}) -- job "
                        "requeued")
                    if consecutive_loaderr >= 3:
                        arm = getattr(safety, "note_search_block", None)
                        until = arm() if callable(arm) else None
                        say("3 page loads refused in a row -- halting "
                            "worker; search/apply hold until "
                            + (until[:16].replace("T", " ") if until
                               else "later"))
                        storage.log_event(conn, "apply_run_stopped",
                                          detail=run_id)
                        break
                    continue   # requeued, not failed: next job (finally
                               # still releases the claim)
                elif ("has been closed" in msg or "TargetClosed" in msg
                        or "Connection closed" in msg
                        or "Target closed" in msg):
                    # someone closed the window: put the job back, reopen
                    # the shared browser (login is cached) and carry on.
                    # Guarded requeue: a job whose submission intent was
                    # already recorded must NEVER be re-armed -- it goes
                    # to 'uncertain' via release_claim instead.
                    requeue(conn, job["job_id"],
                            "browser closed mid-run -- requeued")
                    reopens += 1
                    if reopens > 3:
                        say("browser keeps closing -- worker exits")
                        break
                    say("browser closed -- reopening")
                    try:
                        page.close()
                    except Exception:
                        pass
                    browser.close_session(pw, ctx)
                    pw, ctx, page = browser.new_tab()
                    if not ensure_login_retry(browser, page, say):
                        say("no session after reopen -- exiting")
                        return counters
                    consecutive_loaderr = 0   # fresh browser, fresh streak
                    continue
                # any other error (element/form level) proves pages still
                # load: not a throttle
                consecutive_loaderr = 0
                storage.mark(conn, job["job_id"], "failed",
                             error=f"unexpected: {msg[:200]}")
                say(f"error: {msg[:70]}")
            finally:
                release_claim(conn, job["job_id"])
            if not fast_exit:
                # a fixed 1.5s beat between attempts is a bot signature;
                # humans read the posting for a while first
                time.sleep(random.uniform(3, 8))
        say(f"done: {counters}")
        return counters
    finally:
        try:
            page.close()   # just this worker's tab; the window stays
        except Exception:
            pass
        try:
            if pw is not None:
                browser.close_session(pw, ctx)
        finally:
            conn.close()


def worker_main(site: WorkerSite):
    """Shared __main__ entry: python <site>/worker.py [wid] [dry] [max]."""
    wid = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    dry = len(sys.argv) > 2 and sys.argv[2] == "1"
    mx = int(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3].isdigit() \
        else 0
    run_id = sys.argv[4] if len(sys.argv) > 4 else None
    if len(sys.argv) > 5:
        parent_pid = int(sys.argv[5])

        def exit_when_parent_closes_pipe():
            # The parent owns the write end for the life of this worker.
            os.read(sys.stdin.fileno(), 1)
            os._exit(1)

        with supervised_worker(site.safety.LOCK_FILE, wid, parent_pid):
            threading.Thread(target=exit_when_parent_closes_pipe, daemon=True).start()
            run_worker(site, wid, max_apps=mx or None, dry_run=dry, run_id=run_id)
        return
    run_standalone_worker(site, wid, max_apps=mx or None, dry_run=dry)


def run_standalone_worker(site, wid, max_apps=None, dry_run=False):
    from contextlib import closing
    from core.storage import recover_interrupted_claims

    site.safety.acquire_lock()
    try:
        with closing(site.storage.connect()) as conn:
            recover_interrupted_claims(conn)
        return run_worker(site, wid, max_apps=max_apps, dry_run=dry_run)
    finally:
        site.safety.release_lock()
