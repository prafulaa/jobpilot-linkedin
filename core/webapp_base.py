"""Shared local web dashboard (Flask) for both sites.

webapp.py and webapp_hs.py used to be an 84% copy of each other; they now
describe themselves via DashboardSite and get every route from this
factory. Binding to 127.0.0.1 only; everything stays on this machine.
"""
import re
import socket
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Callable, Optional
from urllib.parse import urlsplit

import yaml
from core.answers import load_answers as load_answers_file
from core.files import write_text_atomically
from flask import Flask, g, jsonify, request, send_file
from werkzeug.utils import secure_filename

ALLOWED_JOB_STATUS = {"discovered", "queued", "skipped"}
RUN_ACTIONS = ("login", "check_login", "search", "triage", "apply",
               "run_all", "outcomes")


def _save_document(upload, path: Path):
    """Validate an upload before atomically publishing it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        upload.save(temporary)
        try:
            if path.suffix.lower() == ".pdf":
                from pypdf import PdfReader

                with temporary.open("rb") as stream:
                    pdf = PdfReader(stream)
                    if pdf.is_encrypted or not len(pdf.pages):
                        raise ValueError("PDF must be readable and have at least one page")
            elif path.suffix.lower() == ".docx":
                from docx import Document

                Document(temporary)
            else:
                with temporary.open("rb") as stream:
                    if stream.read(8) != bytes.fromhex("D0CF11E0A1B11AE1"):
                        raise ValueError("Invalid legacy Word document")
        except Exception as exc:
            raise ValueError("Upload a readable document in the selected format") from exc
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass
class DashboardSite:
    label: str                    # "LinkedIn" / "Handshake"
    port: int
    static_folder: str            # "web" / "web/hs"
    config_name: str              # "config.yaml" / "config_hs.yaml"
    config_header: str            # header written on dashboard saves
    browser: object
    storage: object
    safety: object
    answers_mod: object
    secrets_mod: object
    runner: object
    outcomes_mod: object = None
    documents_mod: object = None  # Handshake document bank endpoints
    profile_dir: Path = None      # session/profile dir for setup state
    queue_status_extra: str = None   # e.g. 'manual' (Indeed ranked list)
    export_name: str = "applications.csv"
    resume_basename: str = "resume"
    secret_user_field: str = "email"          # api field + state key
    default_run_hour: int = 9
    validate_config: Callable[[dict], None] = None   # site extras
    state_extras: Callable[[dict], dict] = None      # extra state keys
    check_secret_user: Callable[[str], Optional[str]] = None  # None = ok

    @property
    def root(self) -> Path:
        return Path(__file__).resolve().parent.parent

    def cfg(self) -> dict:
        from core import config
        return config.load(self.root / self.config_name)

    def write_cfg(self, data: dict):
        content = self.config_header + yaml.safe_dump(
            data, sort_keys=False, allow_unicode=True)
        write_text_atomically(self.root / self.config_name, content)


def _profile_dir(site: DashboardSite) -> Path:
    """Resolve a site's profile dir; sites may pass a callable (e.g.
    Indeed, whose profile dir depends on the real-Chrome/Playwright
    browser mode and can be toggled from the dashboard at runtime)."""
    p = site.profile_dir() if callable(site.profile_dir) else site.profile_dir
    return Path(p)


def make_app(site: DashboardSite) -> Flask:
    # static_folder must be ABSOLUTE: Flask resolves relative paths
    # against THIS module's directory (core/), not the project root --
    # with a relative path the dashboard index 404s on every server
    static_dir = Path(__file__).resolve().parent.parent / site.static_folder
    app = Flask(__name__, static_folder=str(static_dir),
                static_url_path="/static")
    app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024
    app.config["TRUSTED_HOSTS"] = ["127.0.0.1", "localhost", "::1"]

    @app.before_request
    def check_mutation_origin():
        if request.method == "POST":
            origin = request.headers.get("Origin")
            if origin is not None and origin != request.host_url.rstrip("/"):
                return jsonify({"error": "Request must come from this dashboard"}), 403

    @app.before_request
    def validate_json():
        if request.method != "POST":
            return
        rules = {
            "api_job_status", "api_submission_review", "api_run", "api_stop", "api_answers_save",
            "api_config_save", "api_secrets_save", "api_documents_delete",
            "api_automation_save", "record_outcome",
        }
        if request.endpoint in rules:
            g.payload = request.get_json(silent=True)
            if not isinstance(g.payload, dict):
                return jsonify({"error": "Expected a JSON object"}), 400

    runner = site.runner
    storage = site.storage
    safety = site.safety
    browser = site.browser

    _chrome_cache = {"ts": 0.0, "running": False}

    def chrome_running_cached() -> bool:
        import time as _t
        now = _t.time()
        if now - _chrome_cache["ts"] > 5:
            _chrome_cache["running"] = browser.chrome_running()
            _chrome_cache["ts"] = now
        return _chrome_cache["running"]

    def search_hold_minutes() -> int:
        """Minutes left on the site's search-throttle hold (0 = clear or
        the site has no hold hook). LinkedIn records holds in
        data/search_block.json; Handshake never throttles searches."""
        remaining = getattr(safety, "search_block_remaining", None)
        try:
            return max(0, int(remaining())) if callable(remaining) else 0
        except (TypeError, ValueError):
            return 0

    def resume_info() -> dict:
        try:
            path = Path(site.cfg()["profile"].get("resume_path",
                                                  "data/resume.pdf"))
            if not path.is_absolute():
                path = site.root / path
            try:
                rel_path = str(path.relative_to(site.root))
            except ValueError:
                rel_path = str(path)
            exists = path.exists()
            size = 0
            if exists:
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
            return {"exists": exists, "path": rel_path, "size": size,
                    "name": path.name}
        except Exception:
            return {"exists": False, "path": "data/resume.pdf", "size": 0,
                    "name": "resume.pdf"}

    def parse_answers_needed(conn) -> list[dict]:
        out = []
        if not safety.ANSWERS_LOG.exists():
            return out
        active = {r["job_id"]: r for r in conn.execute(
            "SELECT job_id,title,company,error FROM jobs WHERE status='needs_answers'")}
        log = safety.ANSWERS_LOG.read_text(encoding="utf-8")
        # Records start with "<job_id> | ... | Q: ..." and may span lines
        # (multi-line questions). Anchoring the id from the left and
        # " | Q: " from the right survives extra pipes in titles/companies,
        # which the old three-field regex choked on (those jobs vanished
        # silently and corrupted neighbouring questions).
        records, current = {}, None
        for line in log.splitlines():
            m = re.match(r"^([^|\n]+?) \| .* \| Q: (.*)$", line)
            if m:
                current = m[1].strip()
                records[current] = m[2]
            elif current is not None:
                records[current] += "\n" + line
        latest = {jid: q for jid, q in records.items() if jid in active}
        # Jobs whose log record could not be parsed still surface from the
        # error stored on the row itself.
        for jid, row in active.items():
            latest.setdefault(jid, row["error"] or "")
        for i, (job_id, fallback) in enumerate(latest.items()):
            job = active[job_id]
            question = " ".join((job["error"] or fallback).split())
            question = re.sub(r"^missing required:\s*", "", question, flags=re.I)
            options = re.search(r"\s*\(?options:\s*(\[.*\])\)?\s*$", question)
            out.append({"id": i, "job_id": job_id, "title": job["title"] or "",
                        "company": job["company"] or "",
                        "question": question[:options.start()].strip() if options else question,
                        "options": options[1] if options else ""})
        groups = {}
        for row in out:
            key = (" ".join(row["question"].casefold().split()).rstrip("*? "),
                   row["options"])
            group = groups.setdefault(key, dict(row, jobs=set()))
            if row["job_id"]:
                group["jobs"].add(row["job_id"])
        for group in groups.values():
            group["job_count"] = len(group.pop("jobs"))
        return sorted(groups.values(), key=lambda group: -group["job_count"])

    def job_json(row) -> dict:
        d = dict(row)
        d["easy_apply"] = bool(d.get("easy_apply"))
        try:
            url = urlsplit(d.get("url") or "")
            if url.scheme not in ("http", "https") or not url.hostname:
                d["url"] = None
        except ValueError:
            d["url"] = None
        return d

    # ------------------------------------------------ pages
    @app.get("/")
    def index():
        return app.send_static_file("index.html")

    @app.get("/career-review")
    def career_review():
        path = site.root / "data" / "career-review" / "shortlist.html"
        if path.is_file():
            return send_file(path, max_age=0)
        return "Refresh the local employer shortlist with python research_jobs.py.", 404

    # ------------------------------------------------ state
    @app.get("/api/state")
    def api_state():
        conn = storage.connect()
        try:
            c = site.cfg()
            st = storage.stats(conn)
            warmup_days = storage.live_days(conn, include_today=False)
            cap = safety.effective_cap(c, warmup_days)
            today = storage.applications_today(conn)
            r = runner
            # ranked shortlist status: 'queued' everywhere; Indeed's
            # search-and-rank mode ranks into 'manual' instead
            q_statuses = ["queued"] + (
                [site.queue_status_extra] if site.queue_status_extra else [])
            queue_top = []
            for q_status in q_statuses:
                if len(queue_top) >= 5:
                    break
                queue_top.extend(
                    dict(j) for j in storage.get_jobs(
                        conn, q_status, limit=5 - len(queue_top)))
            recent = conn.execute(
                """SELECT job_id, title, company, applied_at, outcome FROM jobs
                   WHERE status = 'applied' AND applied_at IS NOT NULL
                   ORDER BY applied_at DESC LIMIT 5""").fetchall()
            answers_bank = site.answers_mod.load_answers()
            profile = c.get("profile") or {}
            name_parts = str(profile.get("name") or "").split()
            state = {
                "running": r.running(), "action": r.action, "error": r.error,
                "started_at": r.started_at, "finished_at": r.finished_at,
                "stop_armed": safety.kill_switch_active(),
                # bare file existence would keep the buttons disabled
                # forever after a crash -- trust it only for a live PID
                "cli_lock_held": (safety.LOCK_FILE.exists() and not r.running()
                                  and safety.lock_held_by_live_process()),
                "search_hold_minutes": search_hold_minutes(),
                "user_name": profile.get("first_name") or (name_parts[0] if name_parts else "there"),
                "stats": st,
                "today": today, "cap": cap,
                "live_days": storage.live_days(conn),
                "warmup_days": warmup_days,
                "first_run_dry_run": bool(
                    c["safety"].get("first_run_dry_run", True)),
                "resume": resume_info(),
                "has_browser_profile": _profile_dir(site).exists()
                and any(_profile_dir(site).iterdir()),
                "chrome_mode": bool((c.get("browser") or {})
                                    .get("use_real_chrome")),
                "chrome_running": chrome_running_cached(),
                "bot_browser": browser.bot_browser_alive(),
                "auto_login": site.secrets_mod.configured(),
                f"auto_login_{site.secret_user_field}":
                    getattr(site.secrets_mod,
                            f"masked_{site.secret_user_field}")(),
                "answers_count": len(answers_bank),
                "answers_needed": parse_answers_needed(conn),
                "has_career_review": (site.root / "data/career-review/shortlist.html").is_file(),
                "queue_top": queue_top,
                "recent_applied": [dict(j) for j in recent],
                "last_lines": r.recent_lines(6),
                # Cloudflare walls detected/handled today (Indeed logs
                # 'challenge' events; other sites simply report 0)
                "challenges_today": conn.execute(
                    "SELECT COUNT(*) FROM events WHERE kind='challenge' "
                    "AND ts >= ?", (storage.local_day_bounds()[0],)).fetchone()[0],
                # feedback loop: conversion funnel for the stats cards
                "funnel": storage.outcome_stats(conn),
                "track_analytics": storage.track_analytics(conn),
                "tracks_summary": [
                    {
                        "name": tname,
                        "resume": Path(str(spec.get("resume")
                                         or profile.get("resume_path")
                                         or "data/resume.pdf")).name,
                        "keywords_count": len(spec.get("keywords") or []),
                        "skills": (list((spec.get("skills") or {}).keys())[:6]
                                   if isinstance(spec.get("skills"), dict)
                                   else list(spec.get("skills") or [])[:6]),
                    }
                    for tname, spec in (c.get("tracks") or {}).items()
                    if isinstance(spec, dict)
                ],
            }
            if site.state_extras:
                state.update(site.state_extras(c))
            return jsonify(state)
        finally:
            conn.close()

    # ------------------------------------------------ jobs
    @app.get("/api/jobs")
    def api_jobs():
        status = request.args.get("status", "").strip()
        q = request.args.get("q", "").strip().lower()
        try:
            limit = int(request.args.get("limit", 50))
            offset = int(request.args.get("offset", 0))
        except ValueError:
            return jsonify({"error": "limit and offset must be integers"}), 400
        if not 1 <= limit <= 200 or not 0 <= offset <= 2**63 - 1:
            return jsonify({"error": "limit must be 1–200 and offset must be valid"}), 400
        conn = storage.connect()
        try:
            where, params = [], []
            if status and status != "all":
                where.append("status = ?")
                params.append(status)
            if q:
                where.append("(lower(title) LIKE ? OR lower(company) LIKE ?)")
                params += [f"%{q}%", f"%{q}%"]
            clause = ("WHERE " + " AND ".join(where)) if where else ""
            total = conn.execute(f"SELECT COUNT(*) FROM jobs {clause}",
                                 params).fetchone()[0]
            rows = conn.execute(
                f"""SELECT job_id, title, company, location, posted, salary,
                           score, status, source, easy_apply, discovered_at,
                           applied_at, outcome, outcome_at, search_group
                    FROM jobs {clause}
                    ORDER BY score DESC, discovered_at DESC
                    LIMIT ? OFFSET ?""", params + [limit, offset]).fetchall()
        finally:
            conn.close()
        return jsonify({"total": total, "jobs": [dict(r) for r in rows]})

    @app.get("/api/jobs/<job_id>")
    def api_job(job_id):
        try:
            conn = storage.connect()
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?",
                               (job_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            return jsonify({"error": "not found"}), 404
        return jsonify(job_json(row))

    @app.post("/api/jobs/<job_id>/status")
    def api_job_status(job_id):
        data = g.payload
        status = data.get("status")
        if not isinstance(status, str) or status not in ALLOWED_JOB_STATUS:
            return jsonify({"error": f"status must be one of "
                                     f"{sorted(ALLOWED_JOB_STATUS)}"}), 400
        conn = storage.connect()
        try:
            with conn:
                updated = conn.execute(
                    "UPDATE jobs SET status=?, error=NULL WHERE job_id=? "
                    "AND status NOT IN ('applying', 'submitting', 'uncertain', 'applied')",
                    (status, job_id))
                if updated.rowcount == 0:
                    exists = conn.execute("SELECT 1 FROM jobs WHERE job_id=?",
                                          (job_id,)).fetchone()
                    if exists:
                        return jsonify({"error": "Application status is protected"}), 409
                    return jsonify({"error": "Job not found"}), 404
        finally:
            conn.close()
        runner.log(f"dashboard: job {job_id} -> {status}")
        return jsonify({"ok": True})

    @app.post("/api/jobs/<job_id>/submission-review")
    def api_submission_review(job_id):
        decision = g.payload.get("decision")
        if decision not in ("confirmed_applied", "confirmed_not_applied"):
            return jsonify({"error": "Choose the result verified in platform history"}), 400
        from contextlib import closing

        status = "applied" if decision == "confirmed_applied" else "queued"
        with closing(storage.connect()) as conn, conn:
            result = conn.execute(
                """UPDATE jobs SET status=?, error=NULL,
                   applied_at=CASE WHEN ?='applied' THEN applied_at ELSE NULL END
                   WHERE job_id=? AND status='uncertain'""", (status, status, job_id))
            if result.rowcount != 1:
                return jsonify({"error": "This job is no longer awaiting review"}), 409
            storage.log_event(conn, "submission_reviewed", job_id, decision)
        runner.log(f"dashboard: reviewed submission {job_id} -> {status}")
        return jsonify({"ok": True})

    @app.post("/api/jobs/<job_id>/outcome")
    def record_outcome(job_id):
        from contextlib import closing
        from core.storage import utcnow

        result = g.payload.get("outcome")
        if result not in ("viewed", "downloaded", "interview", "rejected", "withdrawn", "unknown"):
            return jsonify({"error": "Choose a recorded employer response"}), 400
        with closing(storage.connect()) as conn, conn:
            saved = conn.execute("UPDATE jobs SET outcome=?, outcome_at=? "
                                 "WHERE job_id=? AND status='applied'",
                                 (None if result == "unknown" else result, utcnow(), job_id))
            if saved.rowcount != 1:
                return jsonify({"error": "Record responses on applied jobs"}), 409
            storage.log_event(conn, "outcome", job_id, result + " (user recorded)")
        return jsonify({"ok": True})

    # ------------------------------------------------ runs
    @app.get("/api/runs")
    def api_runs():
        from contextlib import closing

        with closing(storage.connect()) as conn:
            runs = conn.execute(
                """SELECT runs.*,
                   (SELECT COUNT(*) FROM events WHERE kind='apply_attempt'
                    AND detail=runs.run_id) AS attempts
                   FROM runs ORDER BY started_at DESC, rowid DESC LIMIT 25"""
            ).fetchall()
        return jsonify({"runs": [dict(run) for run in runs]})

    @app.post("/api/run")
    def api_run():
        data = g.payload
        action = data.get("action")
        if action not in RUN_ACTIONS:
            return jsonify({"error": "unknown action"}), 400
        limit = data.get("max")
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 2**63 - 1):
            return jsonify({"error": "max must be a valid positive integer"}), 400
        dry_run = data.get("dry_run", False)
        if not isinstance(dry_run, bool):
            return jsonify({"error": "dry_run must be a boolean"}), 400
        ok, msg = runner.start(
            action, {"dry_run": dry_run, "max": limit})
        # include "error" so non-2xx clients surface the real reason
        # (the JS helper reads data.error) instead of a bare "HTTP 409"
        return jsonify({"ok": ok, "message": msg,
                        **({} if ok else {"error": msg})}), (200 if ok else 409)

    @app.post("/api/stop")
    def api_stop():
        armed = g.payload.get("armed")
        if not isinstance(armed, bool):
            return jsonify({"error": "armed must be a boolean"}), 400
        if armed:
            safety.STOP_FILE.parent.mkdir(parents=True, exist_ok=True)
            safety.STOP_FILE.write_text("stop requested from dashboard\n")
            runner.log("STOP armed -- the bot will halt before the next "
                       "application")
        else:
            safety.STOP_FILE.unlink(missing_ok=True)
            runner.log("STOP disarmed")
        return jsonify({"ok": True, "armed": safety.kill_switch_active()})

    @app.post("/api/run/stop")
    def api_run_stop():
        """User-facing stop: arms the kill switch for the current run and
        auto-disarms when the run ends."""
        if not runner.request_stop():
            return jsonify({"ok": False, "message": "nothing is running"})
        runner.log("STOP requested from dashboard -- halting current run")
        return jsonify({"ok": True})

    @app.post("/api/browser/stop")
    def api_browser_stop():
        """Close the shared bot browser (it normally stays open, logged
        in). It relaunches on demand."""
        browser.shutdown_browser()
        runner.log("dashboard: shared browser closed (relaunches on demand)")
        return jsonify({"ok": True, "bot_browser": browser.bot_browser_alive()})

    # ------------------------------------------------ logs
    @app.get("/api/logs")
    def api_logs():
        try:
            after = int(request.args.get("after", 0))
        except ValueError:
            return jsonify({"error": "after must be an integer"}), 400
        lines, latest_seq = runner.logs_snapshot_after(after)
        return jsonify({"lines": lines,
                        "latest_seq": latest_seq,
                        "running": runner.running(),
                        "action": runner.action})

    @app.post("/api/logs/clear")
    def api_logs_clear():
        runner.clear_logs()
        return jsonify({"ok": True})

    # ------------------------------------------------ answers
    def _shared_bank() -> list:
        """Raw answers_shared.yaml entries (no site merge), so saves can
        tell shared answers apart from site ones. [] when this site's
        answers module predates the shared layer."""
        shared_path = getattr(site.answers_mod, "SHARED_ANSWERS_PATH", None)
        if shared_path is None:
            return []
        return load_answers_file(Path(shared_path))

    @app.get("/api/answers")
    def api_answers():
        site_questions = {q for q, _ in load_answers_file(
            site.answers_mod.ANSWERS_PATH)}
        return jsonify({"items": [
            {"question": q, "answer": a,
             **({} if q in site_questions else {"shared": True})}
            for q, a in site.answers_mod.load_answers()]})

    @app.post("/api/answers")
    def api_answers_save():
        items = g.payload.get("items", [])
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            return jsonify({"error": "items must be a list of answer objects"}), 400
        cleaned = []
        for it in items:
            q = str(it.get("question", "")).strip()
            a = str(it.get("answer", "")).strip()
            if q and a:
                cleaned.append({"question": q, "answer": a})
        if not cleaned:
            return jsonify({"error":
                            "refusing to save an empty answer bank"}), 400
        # Shared answers reach this site through the layered loader;
        # writing them back would freeze them into the site file and
        # cut future answers_shared.yaml edits off. Keep only site
        # overrides (same question, a different answer is deliberate).
        shared = {(q, a) for q, a in _shared_bank()}
        cleaned = [e for e in cleaned
                   if (e["question"].lower(), e["answer"]) not in shared]
        header = (f"# {site.label} answer bank (edited from the "
                  "dashboard).\n"
                  "# Unmatched questions are skipped, never guessed.\n\n")
        content = header + yaml.safe_dump(cleaned, sort_keys=False,
                                          allow_unicode=True)
        write_text_atomically(site.answers_mod.ANSWERS_PATH, content)
        runner.log(f"dashboard: answer bank saved ({len(cleaned)} answers)")
        return jsonify({"ok": True, "count": len(cleaned)})

    @app.post("/api/answers_needed/clear")
    def api_answers_needed_clear():
        safety.ANSWERS_LOG.unlink(missing_ok=True)
        return jsonify({"ok": True})

    @app.post("/api/retry_parked")
    def api_retry_parked():
        try:
            conn = storage.connect()
            cur = conn.execute(
                "UPDATE jobs SET status='discovered', error=NULL "
                "WHERE status IN ('needs_answers','failed') "
                "OR (status='manual' AND error LIKE 'captcha wall%')")
            conn.commit()
        finally:
            conn.close()
        runner.log(f"dashboard: re-queued {cur.rowcount} parked jobs "
                   "for triage")
        return jsonify({"ok": True, "count": cur.rowcount})

    # ------------------------------------------------ config
    @app.get("/api/config")
    def api_config():
        return jsonify({"config": site.cfg(), "resume": resume_info()})

    @app.post("/api/config")
    def api_config_save():
        data = g.payload.get("config")
        if not isinstance(data, dict):
            return jsonify({"error": "config must be an object"}), 400
        try:
            _validate_config_common(data)
            if site.validate_config:
                site.validate_config(data)
            yaml.safe_dump(data)  # must serialize
        except (ValueError, TypeError, AttributeError, OverflowError) as e:
            return jsonify({"error": f"invalid config: {e}"}), 400
        # Validation ran on the full posted object; for the written file
        # only, drop keys that merely echo profile_base.yaml -- otherwise
        # every Settings save would flatten the shared base layer into
        # the site config and freeze it there.
        site.write_cfg(_strip_base_layer(data, _base_config_layer(site)))
        runner.log("dashboard: configuration saved")
        return jsonify({"ok": True})

    @app.post("/api/resume")
    def api_resume():
        f = request.files.get("file")
        if f is None or not f.filename:
            return jsonify({"error": "no file uploaded"}), 400
        ext = Path(f.filename).suffix.lower()
        if ext not in (".pdf", ".docx"):
            return jsonify({"error": "only .pdf or .docx accepted"}), 400
        dest_dir = site.root / "data"
        dest = dest_dir / f"{site.resume_basename}{ext}"
        try:
            _save_document(f, dest)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        c = site.cfg()
        c.setdefault("profile", {})["resume_path"] = \
            f"data/{site.resume_basename}{ext}"
        # only the site's own keys: a resume upload must not flatten the
        # shared profile_base.yaml layer into the site config
        site.write_cfg(_strip_base_layer(c, _base_config_layer(site)))
        runner.log(f"dashboard: resume uploaded -> {dest.name}")
        return jsonify({"ok": True, "resume": resume_info()})

    # ------------------------------------------------ secrets
    @app.get("/api/secrets")
    def api_secrets():
        return jsonify({
            "configured": site.secrets_mod.configured(),
            site.secret_user_field: getattr(
                site.secrets_mod, f"masked_{site.secret_user_field}")()})

    @app.post("/api/secrets")
    def api_secrets_save():
        data = g.payload
        if data.get("clear"):
            site.secrets_mod.clear_secrets()
            runner.log(f"dashboard: {site.label} auto-login credentials "
                       "removed")
            return jsonify({"ok": True, "configured": False,
                            site.secret_user_field: ""})
        user = str(data.get(site.secret_user_field, "")).strip()
        password = str(data.get("password", ""))
        if not user or not password:
            return jsonify({"error": f"both {site.secret_user_field} and "
                                     "password are required"}), 400
        if site.check_secret_user:
            err = site.check_secret_user(user)
            if err:
                return jsonify({"error": err}), 400
        try:
            site.secrets_mod.save_secrets(user, password)
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 400
        runner.log(f"dashboard: {site.label} auto-login credentials saved "
                   f"({getattr(site.secrets_mod, 'masked_'
                              + site.secret_user_field)()})")
        return jsonify({"ok": True, "configured": True,
                        site.secret_user_field:
                            getattr(site.secrets_mod, "masked_"
                                    + site.secret_user_field)()})

    # ------------------------------------------------ export
    @app.get("/api/export.csv")
    def api_export():
        conn = storage.connect()
        try:
            path = storage.export_csv(conn)
        finally:
            conn.close()
        return send_file(path, as_attachment=True,
                         download_name=site.export_name)

    # ------------------------------------------------ documents (Handshake)
    if site.documents_mod is not None:
        docs = site.documents_mod

        @app.get("/api/documents")
        def api_documents():
            return jsonify({"documents": docs.list_docs()})

        @app.post("/api/documents")
        def api_documents_upload():
            f = request.files.get("file")
            if f is None or not f.filename:
                return jsonify({"error": "no file uploaded"}), 400
            name = Path(secure_filename(f.filename))
            if name.suffix.lower() not in (".pdf", ".doc", ".docx"):
                return jsonify({"error":
                                "only .pdf / .doc / .docx accepted"}), 400
            dest = docs.DOCS_DIR / name.name
            try:
                _save_document(f, dest)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            runner.log(f"dashboard: document uploaded -> "
                       f"data/docs/{name.name}")
            return jsonify({"ok": True, "documents": docs.list_docs()})

        @app.post("/api/documents/delete")
        def api_documents_delete():
            name = str(g.payload.get("name", "")).strip()
            # strict charset also rejects Windows reserved device names
            # (CON, NUL, COM1...) whose unlink() raises OSError -> a 500
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]*", name):
                return jsonify({"error": "bad name"}), 400
            p = docs.DOCS_DIR / name
            try:
                if p.exists() and p.parent == docs.DOCS_DIR:
                    p.unlink()
                    runner.log(f"dashboard: document removed ({name})")
            except OSError as e:
                return jsonify({"error": f"could not delete: {e}"}), 400
            return jsonify({"ok": True, "documents": docs.list_docs()})

    # ------------------------------------------------ automation
    @app.get("/api/automation")
    def api_automation():
        au = site.cfg().get("automation") or {}
        return jsonify({"enabled": bool(au.get("enabled")),
                        "run_hour": int(au.get("run_hour",
                                               site.default_run_hour))})

    @app.post("/api/automation")
    def api_automation_save():
        data = g.payload
        c = site.cfg()
        try:
            hour = min(23, max(0, int(data.get("run_hour", site.default_run_hour))))
        except (ValueError, TypeError):
            return jsonify({"error": "run_hour must be a number"}), 400
        c.setdefault("automation", {}).update({
            "enabled": bool(data.get("enabled", False)), "run_hour": hour,
        })
        # same rule as the Settings save: keep the shared layer shared
        site.write_cfg(_strip_base_layer(c, _base_config_layer(site)))
        runner.log(f"dashboard: daily auto-run "
                   f"{'ENABLED' if c['automation']['enabled'] else 'disabled'} "
                   f"at {c['automation']['run_hour']}:00 local")
        return jsonify({"ok": True, **c["automation"]})

    return app


def _base_config_layer(site: DashboardSite) -> dict:
    """The raw profile_base.yaml sitting next to the site config -- the
    middle layer of core.config.load (DEFAULTS < base < site). Read
    through the same cached reader; missing or malformed behaves exactly
    like an empty base."""
    from core import config   # same locator/reader as load()
    cfg_path = site.root / site.config_name
    base_path = cfg_path.parent / "profile_base.yaml"
    if cfg_path.name == "profile_base.yaml" or not base_path.is_file():
        return {}
    try:
        loaded = config._read_yaml_cached(base_path)
    except Exception:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _strip_base_layer(data: dict, base: dict) -> dict:
    """Drop keys whose value deep-equals the base layer's value at the
    same path. Nested dicts recurse; lists compare as whole values (they
    replace, never merge)."""
    out = {}
    for key, value in data.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            stripped = _strip_base_layer(value, base[key])
            if stripped:          # everything matched -> nothing site-specific
                out[key] = stripped
        elif key in base and value == base[key]:
            continue
        else:
            out[key] = value
    return out


def _as_bool(v, default: bool = False) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off", ""):
            return False
        raise ValueError(f"invalid boolean string: {v!r}")
    if v is None:
        return default
    return bool(v)


def _validate_config_common(data: dict):
    """Clamps shared by both sites. Raises ValueError on bad input."""
    from core import config   # same defaults as the CLI loader
    s = data.setdefault("search", {})
    p = data.setdefault("profile", {})
    sc = data.setdefault("scoring", {})
    sf = data.setdefault("safety", {})
    s["max_pages_per_search"] = min(20, max(1, int(
        s.get("max_pages_per_search", 2))))   # upper bound protects the acct
    s["remote_only"] = _as_bool(s.get("remote_only", False), False)
    groups = s.get("keyword_groups") or {}
    flat = []
    for kws in groups.values():
        if not isinstance(kws, list):
            raise ValueError(
                "keyword_groups values must be lists of search phrases")
        flat += [str(k).strip() for k in kws if str(k).strip()]
    if not flat:
        raise ValueError("at least one search keyword is required")
    s["keyword_groups"] = groups
    locs = s.get("locations")
    if locs is None:
        locs = []
    if not isinstance(locs, list) or not all(isinstance(x, str) for x in locs):
        raise ValueError("search.locations must be a list of location names")
    locs = [x.strip() for x in locs if x.strip()]
    if len(locs) > 8:
        raise ValueError("at most 8 search locations")
    s["locations"] = locs
    s.setdefault("location", "United States")
    s.setdefault("date_posted", "week")
    s.setdefault("company_blacklist", [])
    s.setdefault("title_blacklist", [])
    sc["threshold"] = min(100, max(0, int(sc.get("threshold", 45))))
    sc.setdefault("skills", [])
    sf["daily_cap"] = min(50, max(1, int(sf.get("daily_cap", 15))))
    # same defaults as the config loader (15/45): a missing key must not
    # silently re-pace the bot to dashboard-specific values
    sf["delay_min_seconds"] = max(5, int(sf.get("delay_min_seconds",
                                                config.DEFAULTS["safety"]
                                                ["delay_min_seconds"])))
    sf["delay_max_seconds"] = max(sf["delay_min_seconds"] + 1,
                                  int(sf.get("delay_max_seconds",
                                             config.DEFAULTS["safety"]
                                             ["delay_max_seconds"])))
    sf["first_run_dry_run"] = _as_bool(sf.get("first_run_dry_run", True), True)
    data.setdefault("browser", {})
    data["browser"]["use_real_chrome"] = _as_bool(
        data["browser"].get("use_real_chrome", False), False)
    ap = data.setdefault("apply", {})
    ap["workers"] = min(5, max(1, int(ap.get("workers", 1))))
    p.setdefault("phone", "")
    p.setdefault("city", "")
    p.setdefault("resume_path", "data/resume.pdf")


def automation_loop(site: DashboardSite):
    """Standalone-dashboard daily scheduler. The supervisor has its own
    sequenced scheduler; this one keeps a lone `webapp.py` useful."""
    import time as _t
    from contextlib import closing
    from datetime import datetime as _dt
    from core.storage import scheduled_today
    while True:
        try:
            au = site.cfg().get("automation") or {}
            if au.get("enabled"):
                hour = int(au.get("run_hour", site.default_run_hour))
                now = _dt.now()
                # ">=" (not "=="): a run spanning the whole scheduled
                # hour must not silently cancel that day's auto-run --
                # the scheduled_today marker still prevents double fires.
                # Same fix the supervisor's scheduler already has.
                if ((now.hour * 60 + now.minute) >= hour * 60
                        and not site.runner.running()
                        and not site.safety.kill_switch_active()):
                    today = now.date().isoformat()
                    with closing(site.storage.connect()) as conn:
                        already = scheduled_today(conn, site.label, today)
                    if not already:
                        ok, message = site.runner.start("run_all", {"scheduled_day": today})
                        if ok:
                            site.runner.log(f"auto-run requested ({today} {hour}:00 local)")
                        else:
                            site.runner.log(f"auto-run refused: {message}")
        except Exception as e:
            try:
                site.runner.log(f"automation scheduler warning: {e}")
            except Exception:
                pass
        _t.sleep(600)  # check every 10 minutes


def serve(site: DashboardSite, app: Flask):
    probe = socket.socket()
    try:
        probe.bind(("127.0.0.1", site.port))
    except OSError:
        raise SystemExit(
            f"Port {site.port} is already in use -- the {site.label} "
            "dashboard is probably already running (check your open "
            "browser tabs / pythonw processes).")
    finally:
        probe.close()
    print(f"{site.label} dashboard: http://127.0.0.1:{site.port}  "
          "(Ctrl+C to stop)")
    import logging
    import threading
    # the dashboard's own polling floods the werkzeug access log
    logging.getLogger("werkzeug").setLevel(logging.CRITICAL)
    threading.Thread(target=automation_loop, args=(site,), daemon=True,
                     name="daily-automation").start()
    try:
        app.run(host="127.0.0.1", port=site.port, debug=False)
    except OSError as e:
        # the port can still be taken between probe and listen -- keep
        # the friendly message instead of a raw Werkzeug traceback
        raise SystemExit(
            f"Port {site.port} became unavailable ({e}) -- the "
            f"{site.label} dashboard is probably already running.")
