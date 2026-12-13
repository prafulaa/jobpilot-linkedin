"""Build an offline, printable employer shortlist from a dated snapshot."""
from datetime import datetime, timedelta, timezone
import hashlib
from html import escape
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit

from core.files import write_text_atomically
from core.fit import assess
from core.scoring import title_points


def resume_digest(cfg, root):
    path = root / cfg.get("profile", {}).get("resume_path", "data/resume.pdf")
    with path.open("rb") as stream:
        return hashlib.sha256(stream.read()).hexdigest()


def refresh_before_search(path, cfg):
    from core.safety import LockBusy, _open_lock
    folder = path.parent / "data/career-review"
    try:
        with _open_lock(folder / "refresh.guard"):
            reuse = False
            feed_path = folder / "search-terms.json"
            if feed_path.exists():
                feed = json.loads(feed_path.read_text(encoding="utf-8"))
                age = datetime.now(timezone.utc) - datetime.fromisoformat(feed["checked"])
                reuse = timedelta(0) <= age < timedelta(days=1)
                if reuse and feed.get("resume") == resume_digest(cfg, path.parent):
                    return
            command = [sys.executable, str(path.parent / "research_jobs.py"), "--config", str(path)]
            if reuse and (folder.parent / "employer-jobs.json").exists():
                command.append("--reuse")
            subprocess.run(command, cwd=path.parent, timeout=90, check=True,
                           capture_output=True)
    except LockBusy:
        return
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"Employer research refresh deferred ({exc}); continuing with configured searches.")


def load_for_run(path, *, refresh=False):
    """Add fresh market titles only while the underlying resume still matches."""
    from core.config import load
    path = Path(path).resolve()
    cfg = load(path)
    if not cfg["search"].get("use_market_queries"):
        return cfg
    if refresh:
        refresh_before_search(path, cfg)
    try:
        feed = json.loads((path.parent / "data/career-review/search-terms.json").read_text(encoding="utf-8"))
        age = datetime.now(timezone.utc) - datetime.fromisoformat(feed["checked"])
        if not timedelta(0) <= age <= timedelta(days=7) or feed["resume"] != resume_digest(cfg, path.parent):
            return cfg
        groups = cfg["search"]["keyword_groups"]
        known = {q.casefold() for phrases in groups.values() for q in phrases}
        # At most two per family and eight total, so one noisy family
        # cannot crowd the others out of the search schedule.
        picked, per_family = 0, {}
        for item in feed["queries"]:
            group, term = item["family"], item["title"]
            if (group in groups and term.casefold() not in known
                    and per_family.get(group, 0) < 2):
                groups[group].append(term)
                known.add(term.casefold())
                per_family[group] = per_family.get(group, 0) + 1
                picked += 1
            if picked >= 8:
                break
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return cfg


LEVEL_SUFFIX = re.compile(r"\s+(?:I{1,3}|IV|V|VI{1,3}|IX|X|senior|junior|sr\.?|jr\.?|"
                          r"lead|entry[ -]level|intermediate)\b.*$", re.I)
SENIOR_ANYWHERE = re.compile(r"\b(?:staff|senior|sr|principal|architect|manager|"
                             r"director|supervisor|head)\b", re.I)


def _title_stem(title):
    """The searchable core of a posting title: before location/level splits,
    without trailing seniority markers."""
    return LEVEL_SUFFIX.sub("", re.split(r"\s+[–—-]\s+|[,(/]", title or "")[0]).strip()


def mine_titles(conn, cfg, resume, loader=None):
    """Search titles grounded in this machine's stored postings: a title is
    suggested only when the resume-evidence scorer accepted real jobs
    carrying it, no configured query can find that title literally, and at
    least two distinct employers used it. Each suggestion inherits the
    family of the jobs it came from."""
    from core.fit import assess
    from core.resume_variants import resume_text_for_group
    from core.scoring import term_in, title_points
    groups = cfg["search"]["keyword_groups"]
    terms = [q for qs in groups.values() for q in qs]
    known = {q.casefold() for q in terms}
    threshold = cfg["scoring"]["threshold"]
    stems = {}
    for row in conn.execute(
            "SELECT title, company, search_group, description FROM jobs "
            "WHERE title IS NOT NULL AND length(coalesce(description,'')) >= 80 "
            "ORDER BY discovered_at, job_id"):
        stem = _title_stem(row["title"])
        if (not 10 <= len(stem) <= 44 or stem.casefold() in known
                or any(term_in(t, stem) for t in terms)
                or SENIOR_ANYWHERE.search(stem)
                or re.search(r"\bintern(?:ship)?\b", stem, re.I)
                or title_points(cfg, stem)[0] < 8):
            continue
        rec = stems.setdefault(stem.casefold(), {"title": stem, "jobs": 0,
                                                 "companies": set(), "exemplar": row})
        rec["jobs"] += 1
        if row["company"]:
            rec["companies"].add(row["company"].casefold())
    out = []
    for rec in stems.values():
        if len(rec["companies"]) < 2:
            continue
        row = rec["exemplar"]
        text = resume_text_for_group(row["search_group"] or "", cfg, resume, loader)
        fit = assess({"title": rec["title"], "description": row["description"],
                      "location": ""}, cfg, text)
        if fit.score < threshold or fit.family not in groups:
            continue
        rec["family"], rec["matched"], rec["avg"] = fit.family, fit.matched, fit.score
        out.append(rec)
    return sorted(out, key=lambda r: (-len(r["companies"]), -r["avg"],
                                       r["title"].casefold()))


def job_link(job):
    address = job["url"]
    title = escape(job["title"].strip())
    if urlsplit(address).scheme not in ("http", "https"):
        return title
    return f'<a href="{escape(address, quote=True)}">{title}</a>'


def write_review(snapshot, cfg, resume, folder, conn=None, loader=None):
    from core.config import ROOT
    folder.mkdir(parents=True, exist_ok=True)
    try:
        digest = resume_digest(cfg, ROOT)
    except OSError:
        digest = ""
    notes_file = folder / "review-notes.json"
    notes = json.loads(notes_file.read_text(encoding="utf-8")) if notes_file.is_file() else {}
    if notes.get("resume") != digest:
        notes = {}
    jobs = {j["id"]: j for j in snapshot["jobs"]}
    fits = {key: assess(job, cfg, resume) for key, job in jobs.items()}
    ordered = sorted(jobs, key=lambda key: -fits[key].score)
    reviewed = [item for item in notes.get("picks", []) if item["id"] in jobs]
    body = ["<h1>Employer shortlist</h1>",
            f'<p>Checked {escape(snapshot["checked"][:10])} · {len(jobs)} postings · '
            f'{len(snapshot["boards"])-len(snapshot["errors"])} responding sources. '
            'Coverage includes the Washington, DC area and selected North American remote listings.</p>']
    if snapshot["errors"]:
        body.append("<p>Unavailable this refresh: " + escape(", ".join(snapshot["errors"])) + "</p>")
    if reviewed:
        body.append("<h2>Reviewed opportunities</h2><p>Individual reviews dated "
                    + escape(notes.get("reviewed", snapshot["checked"][:10])) + ".</p>")
        for i, item in enumerate(reviewed, 1):
            job = jobs[item["id"]]
            body.append(f'<article><small>{i:02d} &nbsp; {escape(item["priority"])}</small>'
                        f'<h3>{job_link(job)}</h3><p>{escape(job["company"])} · {escape(job["location"])}</p>'
                        f'<p><b>Why it fits.</b> {escape(item["fit"])}</p>'
                        f'<p><b>Check first.</b> {escape(item["check"])}</p>'
                        f'<p><b>Resume edit.</b> {escape(item["edit"])}</p></article>')
    if notes.get("scorecard"):
        body.append("<h2>Resume scorecard</h2><p>Editorial ratings reflect the strength of documented evidence for each role family.</p>")
        for name, rating, why in notes["scorecard"]:
            body.append(f"<p><b>{escape(name)} · {escape(rating)}</b><br>{escape(why)}</p>")
    if notes.get("answers"):
        body.append("<h2>Application answer drafts</h2>")
        for prompt, answer in notes["answers"]:
            body.append(f"<p><b>{escape(prompt)}</b><br>{escape(answer)}</p>")
    if notes.get("replay"):
        body.append("<h2>Historical ranking check</h2><p>Saved application scores compared with the current "
                    "scorer on the same job descriptions. Applied records retain their original scores.</p>")
        for job, old, new, reason in notes["replay"]:
            body.append(f"<p><b>{escape(job)}</b> · {old:g} → {new:g}<br>{escape(reason)}</p>")
    if reviewed and notes.get("previous_queries"):
        from core.scoring import term_in
        current_terms = [q for terms in cfg["search"]["keyword_groups"].values() for q in terms]
        def hits(terms):
            return sum(any(term_in(q, jobs[item["id"]]["title"]) for q in terms) for item in reviewed)
        body.append(f"<p>Literal title-phrase coverage on the {len(reviewed)} reviewed postings: "
                    f'{hits(notes["previous_queries"])} with the previous LinkedIn phrases and '
                    f'{hits(current_terms)} with the current phrases. The shortlist informed tuning. '
                    'This retrospective check measures title coverage; search engines can also match descriptions.</p>')
    if notes.get("sources"):
        body.append("<h2>Project evidence</h2>")
        for source in notes["sources"]:
            body.append(f"<p>{job_link(source)}</p>")
    body.append("<h2>Search terms from current employers</h2>")
    known = {q.casefold() for phrases in cfg["search"]["keyword_groups"].values() for q in phrases}
    suggested = set()
    queries = []
    for key in ordered:
        job, fit = jobs[key], fits[key]
        title = re.split(r"\s+[–—-]\s+|[,(/]", job["title"])[0].strip()
        if (fit.score < cfg["scoring"]["threshold"] or title.casefold() in known | suggested
                or title_points(cfg, title)[0] < 8 or re.search(r"\bintern(ship)?\b", job["title"], re.I)):
            continue
        suggested.add(title.casefold())
        queries.append({"title": title, "family": fit.family, "url": job["url"]})
        body.append(f'<p><b>{escape(title)}</b> · {escape(fit.family)}<br>'
                    f'{escape(", ".join(fit.matched[:5]))} · {job_link(job)}</p>')
        if len(suggested) == 6:
            break
    if not suggested:
        body.append("<p>The configured searches already cover the leading titles in this snapshot.</p>")
    if conn is not None:
        by_family = {}
        for rec in mine_titles(conn, cfg, resume, loader):
            if rec["title"].casefold() not in suggested:
                by_family.setdefault(rec["family"], []).append(rec)
        mined = []
        for family in cfg["search"]["keyword_groups"]:
            mined.extend(by_family.get(family, [])[:2])
        if mined:
            body.append("<h2>Search terms from your saved matches</h2>"
                        "<p>Titles already on stored postings that fit the selected resume "
                        "but that no configured search can find literally. They join the "
                        "market-query feed.</p>")
            for rec in mined[:6]:
                suggested.add(rec["title"].casefold())
                queries.append({"title": rec["title"], "family": rec["family"], "url": ""})
                body.append(f'<p><b>{escape(rec["title"])}</b> · {escape(rec["family"])}<br>'
                            f'{escape(", ".join(rec["matched"][:5]))} · '
                            f'{rec["jobs"]} stored postings, {len(rec["companies"])} employers</p>')
    body.append("<h2>All employer matches</h2><p>Scores compare titles and skills mentioned in each listing with the selected resume. A shared term may describe a preference. Review the employer’s requirements and location before applying.</p>")
    for key in ordered:
        job, fit = jobs[key], fits[key]
        body.append(f'<details><summary>{fit.score:g}/100 · {escape(job["title"])} · '
                    f'{escape(job["company"])}</summary><p>{escape(job["location"])} · {job_link(job)}</p>'
                    f'<p>{escape(fit.explain())}</p></details>')
    page = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>JobPilot employer shortlist</title>
<style>*{box-sizing:border-box}body{max-width:850px;margin:auto;padding:30px 22px 70px;color:#21323b;
font:16px/1.55 'Segoe UI',Arial,sans-serif}h1,h2{color:#143e45;line-height:1.2}
h1{font-size:2.4rem}h2{margin:2.4rem 0 .7rem}article,details{border-top:1px solid #b6c7ca;padding:14px 0}
h3,p{margin:.4rem 0}small{color:#435761;font-weight:650}a{color:#085764}summary{cursor:pointer}
@media print{article,details{break-inside:avoid}h2{break-after:avoid}}</style><main>"""
    write_text_atomically(folder / "shortlist.html", page + "\n".join(body) + "</main></html>")
    write_text_atomically(folder / "search-terms.json", json.dumps(
        {"checked": snapshot["checked"], "resume": digest, "queries": queries}, indent=2))
