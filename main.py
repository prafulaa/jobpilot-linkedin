"""LinkedIn Easy Apply bot -- CLI entry point.

Daily use:
    python main.py run          # search + triage + apply (respects caps)
    python main.py stats        # summary + CSV export

First time:
    python main.py login        # log in manually once in the opened window
"""
import argparse
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent))
from li import applier, browser, safety, search, storage, triage  # noqa: E402

ROOT = Path(__file__).resolve().parent


def load_config(*, refresh=False) -> dict:
    from core.career_review import load_for_run
    return load_for_run(ROOT / "config.yaml", refresh=refresh)


def open_logged_in():
    """Open the browser and establish a LinkedIn session (auto-login if
    credentials are saved). Refuses to continue without one."""
    pw, ctx, page = browser.open_session()
    if not browser.ensure_logged_in(page, log=print, challenge_wait=120):
        print("No LinkedIn session. Save credentials for auto-login "
              "(dashboard Settings, or `python main.py login`).")
        browser.close_session(pw, ctx)
        sys.exit(1)
    return pw, ctx, page


def cmd_login(args):
    pw, ctx, page = browser.open_session()
    try:
        if browser.is_logged_in(page):
            print("Already logged in -- nothing to do.")
            return
        if browser.ensure_logged_in(page, log=print, challenge_wait=300):
            print("Logged in. Session saved; future runs open logged in.")
            return
        print("Automatic login unavailable. Log in to LinkedIn manually in")
        print("the browser window (2FA / captcha are yours to handle).")
        try:
            input("Press ENTER here once you see your LinkedIn feed... ")
        except EOFError:
            page.wait_for_timeout(120000)
        print("Login verified." if browser.is_logged_in(page)
              else "Still not logged in. Run `python main.py login` again.")
    finally:
        browser.close_session(pw, ctx)


def cmd_search(args):
    cfg = load_config(refresh=True)
    safety.acquire_lock()
    conn = storage.connect()
    try:
        pw, ctx, page = open_logged_in()
        try:
            print("Collecting jobs (recommended feed + keyword searches)...")
            c = search.run(conn, page, cfg)
            print(f"Done: {c['new']} new jobs, {c['refreshed']} refreshed, "
                  f"{c['skipped_applied']} already-applied skipped.")
            # score right away so the apply queue is never empty after a
            # search
            out = triage.run(conn, cfg)
            print(f"Scored {out['scored']}: queued {out['queued']}, "
                  f"low-score skipped {out['skipped_low']}, "
                  f"blacklisted {out['skipped_blacklist']}, "
                  f"not ready {out['not_ready']}.")
            st = storage.stats(conn)
            print(f"DB now holds {st['total']} jobs "
                  f"({st.get('discovered', 0)} discovered, "
                  f"{st.get('queued', 0)} queued, {st.get('applied', 0)} applied).")
        finally:
            browser.close_session(pw, ctx)
    finally:
        safety.release_lock()


def cmd_triage(args):
    cfg = load_config()
    conn = storage.connect()
    print("Scoring discovered jobs against resume + skills...")
    out = triage.run(conn, cfg)
    print(f"Scored {out['scored']}: queued {out['queued']}, "
          f"low-score skipped {out['skipped_low']}, "
          f"blacklisted {out['skipped_blacklist']}, "
          f"not ready {out['not_ready']}.")
    triage.print_queue(conn)


def cmd_apply(args):
    cfg = load_config()
    conn = storage.connect()
    dry = args.dry_run
    forced = cfg["safety"].get("first_run_dry_run", True)
    if not dry and forced:
        dry = True
        print("NOTE: config safety.first_run_dry_run=true -> this run is a "
              "DRY RUN (forms filled, nothing submitted).")
        print("      Review data/dry_run_*.png screenshots, then set it to "
              "false in config.yaml for live runs.")
    from li.safety import search_block_remaining
    hold = search_block_remaining()
    if hold and not dry:
        sys.exit(f"LinkedIn is throttled ({hold} min hold) -- apply skipped "
                 "so failed page loads don't burn the queue. Retry later.")
    safety.acquire_lock()
    try:
        from core.storage import recover_interrupted_claims
        recover_interrupted_claims(conn)
        pw, ctx, page = open_logged_in()
        try:
            mode = "DRY RUN" if dry else "LIVE"
            print(f"Applying ({mode})...")
            import uuid
            out = applier.run(conn, page, cfg, dry_run=dry,
                              max_apps=args.max, run_id=uuid.uuid4().hex)
            print(f"Result: submitted={out.get('submitted', 0)} "
                  f"dry_run={out.get('dry_run', 0)} "
                  f"already={out.get('already', 0)} "
                  f"needs_answers={out.get('needs_answers', 0)} "
                  f"failed={out.get('failed', 0)}")
            if out.get("needs_answers"):
                print("Add missing answers to answers.yaml, then reset those "
                      "jobs: python main.py retry")
        finally:
            browser.close_session(pw, ctx)
    finally:
        conn.close()
        safety.release_lock()


def cmd_run(args):
    cmd_search(args)
    cmd_apply(args)


def cmd_stats(args):
    conn = storage.connect()
    st = storage.stats(conn)
    print("== Job bot status ==")
    for k in sorted(st):
        print(f"  {k:12} {st[k]}")
    print(f"  submitted today (local): {storage.applications_today(conn)}")
    print(f"  live days (warm-up):   {storage.live_days(conn)}")
    path = storage.export_csv(conn)
    print(f"  CSV exported: {path}")


def cmd_queue(args):
    conn = storage.connect()
    triage.print_queue(conn, limit=args.limit)


def cmd_worker(args):
    from li.worker import run_worker
    run_worker(args.worker_id)


def cmd_doctor(args):
    """One-command health check with auto-fixes."""
    import subprocess
    import urllib.request
    from li import secrets as secrets_mod

    print("== JobPilot doctor ==")
    ok = lambda label, detail="": print(f"  [OK]   {label}"
                                        + (f" -- {detail}" if detail else ""))
    bad = lambda label, detail="": print(f"  [FAIL] {label}"
                                         + (f" -- {detail}" if detail else ""))

    # 1. stale lock
    if safety.LOCK_FILE.exists():
        try:
            pid = int(safety.LOCK_FILE.read_text().strip())
        except ValueError:
            pid = -1
        if pid > 0 and not safety.pid_alive(pid):
            safety.LOCK_FILE.unlink(missing_ok=True)
            ok("stale lock", f"removed (PID {pid} is gone)")
        elif pid > 0:
            bad("lock held by live process", f"PID {pid} -- a run is active")
        else:
            safety.LOCK_FILE.unlink(missing_ok=True)
            ok("corrupt lock", "removed")
    else:
        ok("no stale lock")

    # 2. dashboard server
    try:
        urllib.request.urlopen("http://127.0.0.1:8637/api/state", timeout=3)
        ok("dashboard", "http://127.0.0.1:8637 is up")
    except Exception:
        print("  [FIX]  dashboard down -- starting it ...")
        subprocess.Popen([sys.executable, "webapp.py"], cwd=str(ROOT),
                         creationflags=subprocess.CREATE_NO_WINDOW)
        import time as _t
        _t.sleep(4)
        try:
            urllib.request.urlopen("http://127.0.0.1:8637/api/state",
                                   timeout=3)
            ok("dashboard", "started -> http://127.0.0.1:8637")
        except Exception:
            bad("dashboard", "failed to start; run: python webapp.py")

    # 3. database
    try:
        conn = storage.connect()
        integ = conn.execute("PRAGMA integrity_check").fetchone()[0]
        st = storage.stats(conn)
        ok("database", f"{integ}; {st}")
    except Exception as e:
        bad("database", str(e)[:80])

    # 4. resume + answers + auto-login
    cfg_full = load_config()
    try:
        rp = ROOT / cfg_full["profile"].get("resume_path", "data/resume.pdf")
        ok("resume") if rp.exists() else bad("resume", f"missing: {rp}")
    except Exception:
        bad("resume", "config unreadable")
    n_ans = len(__import__("li.answers", fromlist=["x"]).load_answers())
    ok("answer bank", f"{n_ans} entries") if n_ans >= 5 \
        else bad("answer bank", "too few entries")
    ok("auto-login", secrets_mod.masked_email() or "not configured")

    # 5. login session (optional, opens the browser briefly)
    if args.check_login:
        from li import browser
        pw, ctx, page = browser.open_session()
        try:
            ok("LinkedIn session") if browser.is_logged_in(page) \
                else bad("LinkedIn session", "logged out; auto-login will "
                                          "handle it on the next run")
        finally:
            browser.close_session(pw, ctx)
    print("== doctor done ==")


def cmd_ui(args):
    import webapp
    webapp.serve(webapp.SITE, webapp.app)


def cmd_browse(args):
    """Open the bot's browser profile for manual use (profile warm-up)."""
    pw, ctx, page = browser.open_session()
    if not browser.ensure_logged_in(page, log=print, challenge_wait=300):
        print("Log in in the window if needed.")
    page.goto("https://www.linkedin.com/jobs/collections/recommended/")
    print("Browser open -- use it like a normal person would: scroll the")
    print("feed, open job posts, maybe hand-apply to 1-2 Easy Apply jobs.")
    try:
        input("Press ENTER here when done (the shared window stays open)... ")
    except EOFError:
        page.wait_for_timeout(30 * 60 * 1000)
    browser.close_session(pw, ctx)


def cmd_retry(args):
    """Re-queue jobs parked for missing answers, failures, or captcha
    walls (a later run with a fresh session often gets through)."""
    conn = storage.connect()
    cur = conn.execute(
        "UPDATE jobs SET status='discovered', error=NULL "
        "WHERE status IN ('needs_answers','failed') "
        "OR (status='manual' AND error LIKE 'captcha wall%')")
    conn.commit()
    print(f"Re-queued {cur.rowcount} jobs. Run `python main.py triage` next.")



def cmd_outcomes(args):
    """Harvest post-submission outcomes from the platform's applications
    page (viewed / rejected / interview) and print the conversion report
    per search group."""
    from li import outcomes
    conn = storage.connect()
    safety.acquire_lock()
    try:
        pw, ctx, page = open_logged_in()
        try:
            out = outcomes.harvest(page, conn, log=print)
            print(f"Cards: {out['cards']}, matched: {out['matched']}, "
                  f"updated: {out['updated']} "
                  f"(kept stronger: {out['kept_stronger']})")
        finally:
            browser.close_session(pw, ctx)
    finally:
        safety.release_lock()
    print()
    print("Conversion by search group:")
    outcomes.report(conn)



def cmd_check(args):
    """Selector self-check: drive the form engine against the REAL
    captured pages in tests/fixtures (scope finding, question extraction,
    footer buttons, dropdowns). Run this after touching any selector --
    a silent selector drift is a zero-application morning."""
    import pytest
    print("Running form-engine fixture checks against captured pages...")
    code = pytest.main(["tests/test_form_engine.py", "-q",
                        "--no-header", "-x"])
    if code == 0:
        print("All selector/form-engine checks passed.")
    else:
        print("CHECKS FAILED -- a selector probably drifted. Compare "
              "tests/fixtures/*.html (real captured pages) with the "
              "selectors in li/applier.py / hs/applier.py.")
    return code



def cmd_prune(args):
    """Trim data/qa to the newest captures per kind (parked pages,
    failure shots, dry runs). Recon HTML for outcomes calibration and any
    unprefixed files are never touched."""
    from core.housekeeping import keep_map, prune_qa, qa_size_mb
    qa = ROOT / "data" / "qa"
    before = qa_size_mb(qa)
    out = (prune_qa(qa, keep=keep_map(args.keep)) if args.keep
           else prune_qa(qa))
    after = qa_size_mb(qa)
    print(f"Pruned {out['deleted']} file(s) ({out['freed_kb']} KB), "
          f"kept {out['kept']}: {before} MB -> {after} MB")


def main():
    p = argparse.ArgumentParser(description="LinkedIn Easy Apply bot")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("ui", help="launch the web dashboard (127.0.0.1:8637)")
    sp_doc = sub.add_parser("doctor", help="health check with auto-fixes")
    sp_doc.add_argument("--check-login", action="store_true",
                        help="also verify the LinkedIn session (opens "
                             "the browser briefly)")
    sp = sub.add_parser("_worker", help=argparse.SUPPRESS)
    sp.add_argument("worker_id", type=int)

    sp = sub.add_parser("prune", help="trim data/qa debug captures to the newest per kind")
    sp.add_argument("--keep", type=int, default=None,
                   help="files to keep per kind (default: built-in limits)")
    sub.add_parser("check", help="verify form-engine selectors against captured pages")
    sub.add_parser("login", help="open browser and log in manually (once)")
    sub.add_parser("browse", help="open the bot's browser for manual "
                                   "warm-up / hand-applying")

    sp = sub.add_parser("search", help="collect jobs into the DB")
    sp.add_argument("--dry-run", action="store_true")

    sub.add_parser("triage", help="score discovered jobs and build the queue")

    sp = sub.add_parser("apply", help="submit queued applications")
    sp.add_argument("--dry-run", action="store_true",
                    help="fill forms but never click Submit")
    sp.add_argument("--max", type=int, default=None,
                    help="limit number of applications this run")

    sp = sub.add_parser("run", help="search + triage + apply in one go")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--max", type=int, default=None)

    sub.add_parser("outcomes", help="check application responses (viewed/rejected) and update jobs")
    sub.add_parser("stats", help="print summary and export CSV")
    backup = sub.add_parser("backup", help="create a consistent SQLite snapshot")
    backup.add_argument("destination", type=Path)
    restore = sub.add_parser("restore", help="restore a snapshot to a missing site database")
    restore.add_argument("source", type=Path)

    sp = sub.add_parser("queue", help="show top queued jobs")
    sp.add_argument("--limit", type=int, default=15)

    sub.add_parser("retry", help="re-queue needs_answers/failed jobs")

    args = p.parse_args()
    if args.cmd in ("backup", "restore"):
        import sqlite3
        from core.storage import backup_database
        try:
            if args.cmd == "backup":
                backup_database(storage.DB_PATH, args.destination)
                print(f"Database snapshot saved to {args.destination}")
            else:
                safety.acquire_lock()
                try:
                    db_path = storage.DB_PATH
                    for suffix in ("", "-wal", "-shm"):
                        if db_path.with_name(db_path.name + suffix).exists():
                            raise ValueError("Stop JobPilot and move the old database and its sidecars together before restoring")
                    backup_database(args.source, db_path)
                finally:
                    safety.release_lock()
                print(f"Database restored to {db_path}")
        except (OSError, ValueError, sqlite3.Error) as exc:
            p.error(str(exc))
        return

    sys.exit(
        {"login": cmd_login, "check": cmd_check, "prune": cmd_prune, "search": cmd_search, "triage": cmd_triage,
        "apply": cmd_apply, "run": cmd_run, "stats": cmd_stats,
        "queue": cmd_queue, "retry": cmd_retry, "ui": cmd_ui,
        "outcomes": cmd_outcomes,
        "browse": cmd_browse, "doctor": cmd_doctor,
        "_worker": cmd_worker}[args.cmd](args) or 0)


if __name__ == "__main__":
    main()
