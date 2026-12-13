"""Post-submission outcome matching, shared by both sites.

The bots record 'applied' and stop; the platforms keep the real status
(resume viewed, not proceeding, interview...) on their applications
pages. Site harvesters scrape those pages and hand each card here as
{job_id?, title, company, status_text}; we map the status phrase to a
normalized outcome and store it on the job.

Outcome ranking: a stronger later state always replaces a weaker one,
and 'viewed' never downgrades 'rejected' (mirrored in storage.set_outcome).
"""
import re
from typing import List, Optional

# Priority order: first match wins, strongest signal first.
STATUS_MAP = (
    ("interview", ("interview", "offer", "hired")),
    ("rejected", ("not proceeding", "no longer considering",
                  "no longer under consideration", "not selected",
                  "declined", "moved on with other candidates",
                  "decided to move forward with other",
                  "application was not selected")),
    ("withdrawn", ("withdrawn",)),
    ("viewed", ("resume viewed", "profile viewed", "reviewed",
                "was viewed")),
    ("downloaded", ("resume downloaded", "downloaded")),
)

JOB_URL_ID = re.compile(r"/jobs/(?:view|postings)/?(\d+)")


def match_outcome(status_text: str) -> Optional[str]:
    low = (status_text or "").lower()
    if not low:
        return None
    for outcome, phrases in STATUS_MAP:
        if any(p in low for p in phrases):
            return outcome
    return None


def job_id_from_url(url: str) -> Optional[str]:
    m = JOB_URL_ID.search(url or "")
    return m.group(1) if m else None


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).strip()


def _applied_candidates(conn) -> list:
    """All applied rows with their normalized title+company, fetched and
    normalized ONCE per harvest (a per-card full scan + re-normalize was
    O(cards x applied) regex work)."""
    out = []
    for r in conn.execute("SELECT * FROM jobs WHERE status = 'applied'"):
        cand = _norm(f"{r['title']} {r['company']}")
        if cand:
            out.append((cand, r))
    return out


def fuzzy_match_job(conn, title: str, company: str,
                    job_id: Optional[str] = None, cutoff: int = 78,
                    candidates: Optional[list] = None):
    """Find our DB row for a platform card: exact job_id when the card
    links back to the posting, else best fuzzy title+company among
    applied jobs. Pass `candidates` from _applied_candidates to skip the
    per-call scan."""
    from rapidfuzz import fuzz
    if job_id:
        row = conn.execute(
            "SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is not None:
            return row
    target = _norm(f"{title} {company}")
    if not target:
        return None
    if candidates is None:
        candidates = _applied_candidates(conn)
    best, best_score = None, 0.0
    twords = len(target.split())
    for cand, r in candidates:
        score = fuzz.token_set_ratio(target, cand)
        # Subset inflation guard: a 1-2 word card ("Engineer") token-set-
        # matches any longer row at ~100. Penalize word-count asymmetry so
        # a generic card can never adopt a specific posting's outcome.
        asym = abs(len(cand.split()) - twords)
        score -= 8 * asym
        if score > best_score:
            best, best_score = r, score
    return best if best_score >= cutoff else None


def apply_outcomes(conn, items, log=print) -> dict:
    """items: [{job_id?, title, company, status_text}]. Returns counters."""
    from core.storage import set_outcome
    out = {"cards": len(items), "matched": 0, "updated": 0,
           "kept_stronger": 0}
    candidates = _applied_candidates(conn)   # one scan per harvest
    for it in items:
        outcome = match_outcome(it.get("status_text") or "")
        if outcome is None:
            continue
        row = fuzzy_match_job(conn, it.get("title") or "",
                              it.get("company") or "",
                              job_id=it.get("job_id"),
                              candidates=candidates)
        if row is None:
            continue
        out["matched"] += 1
        # Promote BEFORE the unchanged short-circuit: an uncertain job
        # whose outcome was already recorded by an earlier harvest must
        # still graduate to 'applied', or it stays uncertain forever.
        if (row["status"] in ("uncertain", "submitting")
                and row["job_id"] == it.get("job_id")):
            # Positive history evidence identifies the exact posting.
            with conn:
                conn.execute(
                    "UPDATE jobs SET status='applied', error=NULL "
                    "WHERE job_id=? AND status IN ('uncertain', 'submitting')",
                    (row["job_id"],))
        if row["outcome"] == outcome:
            out["unchanged"] = out.get("unchanged", 0) + 1
            continue
        if set_outcome(conn, row["job_id"], outcome,
                       detail=it.get("status_text", "")[:120]):
            out["updated"] += 1
            log(f"outcome: {row['title'][:40]} @ {row['company'][:24]} "
                f"-> {outcome}")
        else:
            out["kept_stronger"] += 1
    return out


def print_report(conn, log=print, min_applied: int = 10):
    """Human-readable funnel: per-search table, score bands, and tuning
    advice. Shared by both sites' `outcomes` commands."""
    rows = conversion_report(conn, group_by_search=True)
    log("Conversion by search group:")
    for r in rows:
        log(f"  {r['group'][:28]:<28} applied={r['applied']:<3} "
            f"viewed={r['viewed'] + r['downloaded']:<3} "
            f"rejected={r['rejected']:<3} interview={r['interview']:<2} "
            f"(view {r['view_rate']}%, reply {r['reply_rate']}%)")
    bands = score_band_report(conn)
    if bands:
        log("Score bands (does the score predict responses?):")
        for b in bands:
            log(f"  {b['band']:>7} applied={b['applied']:<3} "
                f"harvested={b['harvested']:<3} "
                f"(view {b['view_rate']}%, reply {b['reply_rate']}%)")
    log("Search tuning uses applications at least 14 days old.")
    for s in suggestions(conn, min_applied=min_applied, min_age_days=14):
        log("SUGGESTION: " + s)
    return rows


def score_band_report(conn, *, min_age_days: int = 0) -> list[dict]:
    """Do scores actually predict responses? Funnel by score band over
    submitted applications -- the scorer's own validation."""
    bands = ((0, 30), (30, 45), (45, 60), (60, 75), (75, 101))
    out = []
    for lo, hi in bands:
        rows = conn.execute(
            """SELECT outcome FROM jobs WHERE status = 'applied'
               AND score IS NOT NULL AND score >= ? AND score < ?
               AND (? = 0 OR julianday(applied_at) <= julianday('now') - ?)""",
            (lo, hi, min_age_days, min_age_days)).fetchall()
        if not rows:
            continue
        d = {"band": f"{lo}-{hi if hi <= 100 else 100}", "applied": len(rows)}
        for key in ("viewed", "downloaded", "rejected", "interview",
                    "withdrawn"):
            d[key] = sum(1 for r in rows if r["outcome"] == key)
        d["harvested"] = sum(1 for r in rows if r["outcome"])
        a = max(1, d["applied"])
        d["view_rate"] = round(100 * d["harvested"] / a, 1)
        d["reply_rate"] = round(
            100 * (d["rejected"] + d["interview"]) / a, 1)
        out.append(d)
    return out


def suggestions(conn, min_applied: int = 5, *, min_age_days: int = 0) -> List[str]:
    """Plain-language tuning advice from the funnel. Needs harvested
    outcomes to say anything; silent until then."""
    rows = conversion_report(conn, group_by_search=True, min_age_days=min_age_days)
    harvested = sum(r["viewed"] + r["downloaded"] + r["rejected"]
                    + r["interview"] + r["withdrawn"] for r in rows)
    if harvested < min_applied:
        return []
    out = []
    scored = [r for r in rows if r["applied"] >= min_applied]
    if len(scored) >= 2:
        ranked = sorted(scored, key=lambda r: -r["reply_rate"])
        best = ranked[0]
        if best["reply_rate"] > 0:
            out.append(f"'{best['group']}' converts best "
                       f"({best['reply_rate']}% reply) -- feed it more "
                       f"keywords or a higher page cap")
        dead = [r for r in ranked if r["reply_rate"] == 0
                and r["applied"] >= min_applied]
        for r in dead:
            if r is not best:
                out.append(f"'{r['group']}' has {r['applied']} applications"
                           + (f" and {r['viewed']} views" if r["viewed"]
                              else " and not a single view")
                           + " -- tighten its keywords or drop the search")
    # does the score predict anything?
    bands = score_band_report(conn, min_age_days=min_age_days)
    usable = [b for b in bands if b["applied"] >= min_applied]
    if len(usable) >= 2:
        top_half = [b for b in usable if b["applied"] and
                    int(b["band"].split("-")[0]) >= 45]
        low_half = [b for b in usable if
                    int(b["band"].split("-")[0]) < 45]
        def rate(bs):
            tot = sum(b["applied"] for b in bs) or 1
            return sum(b["harvested"] for b in bs) / tot
        if top_half and low_half and rate(top_half) <= rate(low_half):
            out.append("scores are NOT predicting views (low-score jobs "
                       "get viewed as often as high-score ones) -- lower "
                       "the threshold or retrain the skill list")
    return out


def conversion_report(conn, group_by_search: bool = False, *,
                      min_age_days: int = 0) -> list[dict]:
    """Applications by group with their outcome funnel -- the feedback
    loop that tells you which searches actually convert."""
    sql = """SELECT search_group AS grp, outcome, COUNT(*) AS c
             FROM jobs WHERE status = 'applied'
             AND (? = 0 OR julianday(applied_at) <= julianday('now') - ?)
             GROUP BY search_group, outcome"""
    agg: dict = {}
    for r in conn.execute(sql, (min_age_days, min_age_days)):
        grp = (r["grp"] or "(direct)") if group_by_search else "all"
        d = agg.setdefault(grp, {"group": grp, "applied": 0, "viewed": 0,
                                 "rejected": 0, "interview": 0,
                                 "withdrawn": 0, "downloaded": 0,
                                 "unknown": 0})
        d["applied"] += r["c"]
        d[r["outcome"] or "unknown"] = d.get(r["outcome"] or "unknown", 0) \
            + r["c"]
    for d in agg.values():
        a = max(1, d["applied"])
        d["view_rate"] = round(
            100 * (d["viewed"] + d["downloaded"] + d["rejected"]
                   + d["interview"]) / a, 1)
        d["reply_rate"] = round(
            100 * (d["rejected"] + d["interview"]) / a, 1)
    return sorted(agg.values(), key=lambda d: -d["applied"])
