"""Stage B: score discovered jobs against your resume and config skills.

The scoring formula lives in core/scoring.py (word-boundary skill
matching, graduated title score, bigram resume keywords, honest recency,
junk-title penalty, duplicate detection). This module keeps LinkedIn's
guards (blacklist, experience level, Easy Apply) and the run loop."""
import re
from pathlib import Path

from . import storage
from core.fit import triage_inputs
from core.scoring import (  # noqa: F401  (re-exported for compatibility)
    dedupe_queue,
    resume_keywords,
    score_job,
)

ROOT = Path(__file__).resolve().parent.parent

def _parse_resume(path) -> str:
    try:
        if path.suffix.lower() == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(str(path))
            return "\n".join((p.extract_text() or "") for p in reader.pages)
        if path.suffix.lower() == ".docx":
            import docx
            d = docx.Document(str(path))
            return "\n".join(p.text for p in d.paragraphs)
    except Exception as e:
        print(f"  Warning: could not parse resume ({e}) -- scoring without it.")
    return ""




def load_resume_text(cfg: dict) -> str:
    path = Path(cfg["profile"].get("resume_path", "data/resume.pdf"))
    if not path.is_absolute():
        path = ROOT / path
    if not path.exists():
        return ""
    return _parse_resume(path)

def _blacklisted(cfg: dict, job) -> str | None:
    if cfg["search"].get("easy_apply_only", True) and not job["easy_apply"]:
        return "not Easy Apply (external ATS)"
    title = (job["title"] or "").lower()
    company = (job["company"] or "").lower()
    for bad in cfg["search"].get("title_blacklist", []) or []:
        if bad.lower() in title:
            return f"title blacklist: '{bad}'"
    for bad in cfg["search"].get("company_blacklist", []) or []:
        if bad.lower() in company:
            return f"company blacklist: '{bad}'"
    return None


# Title words for levels ABOVE the highest selected experience level
# (search.experience_levels, LinkedIn f_E codes). With Mid-Senior (4)
# selected, senior/lead/manager titles stay allowed; director-and-above
# go. Lower caps block their own tiers too.
_LEVEL_BLOCKWORDS = {
    1: ("senior", "sr", "lead", "principal", "staff", "manager",
        "architect", "director", "head of", "chief", "vp", "president",
        "executive"),
    2: ("senior", "sr", "lead", "principal", "staff", "manager",
        "architect", "director", "head of", "chief", "vp", "president",
        "executive"),
    3: ("senior", "sr", "lead", "principal", "staff", "manager",
        "architect", "director", "head of", "chief", "vp", "president",
        "executive"),
    4: ("principal", "staff", "director", "head of", "chief", "vp",
        "president", "executive"),
    5: ("chief", "vp", "president", "executive"),
    6: (),
}
_ABOVE_RE: dict[int, "re.Pattern[str]"] = {}


def _above_level(cfg: dict, title: str) -> str | None:
    """The blocking seniority word if this title sits above the selected
    experience levels, else None. No levels configured -> no guard."""
    levels = (cfg.get("search", {}).get("experience_levels")) or []
    if not levels:
        return None
    top = max(int(x) for x in levels)
    rx = _ABOVE_RE.get(top)
    if rx is None:
        words = _LEVEL_BLOCKWORDS.get(top, ())
        rx = re.compile(r"\b(?:" + "|".join(words) + r")\b", re.I) \
            if words else re.compile(r"(?!x)x")
        _ABOVE_RE[top] = rx
    m = rx.search(title or "")
    return m.group(0).lower() if m else None


def run(conn, cfg: dict) -> dict:
    score_match, jobs = triage_inputs(conn, cfg, load_resume_text(cfg), _parse_resume, storage)

    threshold = float(cfg["scoring"].get("threshold", 45))
    out = {"scored": 0, "queued": 0, "skipped_low": 0, "skipped_blacklist": 0,
           "not_ready": 0, "manual": 0}

    # Score everything in memory, then land each outcome group with ONE
    # bulk update + commit (per-job commits made this stage crawl on a
    # multi-thousand-job DB).
    to_queue: list[tuple] = []      # (status, error, score, detail, job_id)
    to_skip_low: list[tuple] = []
    to_manual: list[tuple] = []
    to_skip_blacklist: list[tuple] = []
    for job in jobs:
        bad = _blacklisted(cfg, job)
        if bad == "not Easy Apply (external ATS)":
            # separate manual queue: one click to open and apply by hand
            manual_score, detail = score_match(job) or (None, None)
            to_manual.append(("manual", None, manual_score, detail, job["job_id"]))
            out["manual"] += 1
            continue
        if bad:
            to_skip_blacklist.append(("skipped", bad, 0.0, None,
                                      job["job_id"]))
            out["skipped_blacklist"] += 1
            continue
        over = _above_level(cfg, job["title"] or "")
        if over:
            to_skip_blacklist.append(
                ("skipped", f"above experience level ({over})", 0.0, None,
                 job["job_id"]))
            out["skipped_level"] = out.get("skipped_level", 0) + 1
            continue
        result = score_match(job)
        if result is None:
            out["not_ready"] += 1
            continue
        score, detail = result
        out["scored"] += 1
        if score >= threshold:
            to_queue.append(("queued", None, score, detail, job["job_id"]))
            out["queued"] += 1
        else:
            to_skip_low.append(
                ("skipped", f"score {score} below threshold {threshold}",
                 score, detail, job["job_id"]))
            out["skipped_low"] += 1

    # duplicate postings (same title+company via another search or a
    # repost) consume ONE queue slot -- the best-scored copy wins
    if cfg.get("scoring", {}).get("dedupe", True) and to_queue:
        by_id = {job["job_id"]: job
                 for job in jobs}
        scores = {entry[4]: entry[2] for entry in to_queue}
        candidates = sorted((by_id[job_id] for job_id in scores),
                            key=lambda row: -scores[row["job_id"]])
        existing = [r for r in storage.job_headers(
            conn, ("queued", "applying", "submitting", "uncertain", "applied"))
            if r["job_id"] not in by_id]
        existing += storage.cross_board_headers(
            conn, [storage.DATA / "hs_jobs.db", storage.DATA / "indeed_jobs.db"],
            data_dir=storage.DATA)
        keep, dupes = dedupe_queue(candidates, existing)
        keep_ids = {r["job_id"] for r in keep}
        to_queue = [t for t in to_queue if t[4] in keep_ids]
        for job, kept_id in dupes:
            to_skip_low.append(
                ("skipped", f"duplicate posting of {kept_id}",
                 scores.get(job["job_id"]), "same job found elsewhere",
                 job["job_id"]))
        out["queued"] = len(to_queue)
        out["duplicates"] = len(dupes)
        if dupes:
            print(f"  Dropped {len(dupes)} duplicate posting(s).")

    storage.mark_many(conn, to_queue + to_skip_low + to_manual
                      + to_skip_blacklist)

    # also demote jobs already sitting in the queue above the configured
    # experience level, so they stop consuming applications
    demote = [("skipped",
               f"above experience level ({_above_level(cfg, r['title'] or '')})",
               r["score"], r["score_detail"], r["job_id"])
              for r in storage.get_jobs(conn, "queued")
              if _above_level(cfg, r["title"] or "")]
    storage.mark_many(conn, demote)
    out["demoted_seniority"] = len(demote)
    if demote:
        print(f"  Demoted {len(demote)} queued job(s) above your "
              "experience level.")
    return out


def print_queue(conn, limit: int = 15):
    rows = storage.get_jobs(conn, "queued", limit=limit)
    if not rows:
        print("  (queue is empty)")
        return
    print("  Top queued jobs (score, title @ company):")
    for r in rows:
        print(f"    {r['score'] or 0:5.1f}  {(r['title'] or '?')[:55]}"
              f" @ {(r['company'] or '?')[:30]}")
