"""Tests for the shared job scorer (core/scoring.py)."""
import pytest

from core.scoring import (
    JUNK_RE,
    dedupe_key,
    dedupe_queue,
    match_skills,
    recency_points,
    resume_keywords,
    resume_points,
    score_job,
    skills_points,
    term_in,
    title_points,
)

CFG = {
    "scoring": {"skills": ["python", "java", "javascript", "sql",
                           "power bi", "c++", ".net", "excel"],
                "threshold": 45},
    "search": {"keyword_groups": {"Searches": [
        "IT Support Specialist", "Systems Administrator", "SOC Analyst",
    ]}},
}

JD = ("we need a help desk hero with python and sql skills. "
      "duties include windows administration, active directory, "
      "ticketing and excel reports. " * 3)


# ------------------------------------------------------------ term match

def test_term_matching_boundaries():
    assert term_in("python", "strong python developer") is True
    assert term_in("python", "python3 scripting") is True      # \b before 3
    assert term_in("java", "java developer") is True
    # THE classic false positive, now fixed:
    assert term_in("java", "javascript and typescript") is False
    assert term_in("javascript", "senior javascript engineer") is True
    # multi-word / compact forms
    assert term_in("power bi", "dashboards in power bi") is True
    assert term_in("power bi", "powerbi reports") is True
    assert term_in("machine learning", "machine-learning models") is True
    # symbolic skills
    assert term_in("c++", "c++ and systems experience") is True
    assert term_in("c++", "c and c++ tooling") is True
    assert term_in("c#", "c#/.net shop") is True
    assert term_in(".net", "asp.net mvc") is True
    # plural tolerance
    assert term_in("ticket", "managing tickets") is True


def test_match_skills_no_substring_hits():
    jd = "javascript developer with react and node"
    have = match_skills(jd, ["java", "javascript"])
    assert have == ["javascript"]


# ------------------------------------------------------------ components

def test_skills_points_weighted_and_capped():
    pts, desc = skills_points("python and sql shop", CFG)
    assert 0 < pts <= 40 and "python" in desc and "sql" in desc
    # weights: python counts double
    cfg = {"scoring": {"skills": ["python", "excel"],
                       "skill_weights": {"python": 3.0}}}
    pts_py, _ = skills_points("python only", cfg)
    pts_ex, _ = skills_points("excel only", cfg)
    assert pts_py == pytest.approx(3 * pts_ex)
    assert skills_points("nothing here", CFG)[0] == 0.0


def test_title_points_graduated():
    # exact phrase in title -> full 15
    pts, label = title_points(CFG, "IT Support Specialist (Night)")
    assert pts == 15.0
    # near-miss: strong token overlap but not the exact phrase
    pts, label = title_points(CFG, "IT Support Technician")
    assert pts == 8.0 and "strong" in label
    # plural fold: 'System Administrator' ~ keyword 'Systems Administrator'
    pts, _ = title_points(CFG, "System Administrator I")
    assert pts == 8.0
    # unrelated title
    pts, label = title_points(CFG, "Registered Nurse")
    assert pts == 0.0


def test_resume_keywords_keeps_bigrams_drops_boilerplate():
    text = ("Managed active directory and help desk operations. "
            "Built dashboards with power bi and sql. George Mason "
            "University, Bachelor degree. References available. "
            "Active directory daily. Help desk hero. " * 2)
    kws = resume_keywords(text)
    joined = " ".join(kws)
    assert "active directory" in joined          # bigram survives
    assert "power bi" in joined or "powerbi" in joined
    for junk in ("university", "bachelor", "references", "george",
                 "mason", "degree", "data"):
        assert junk not in kws
    # bigram matching is word-bounded, not substring
    pts, desc = resume_points("senior help desk and active directory role",
                              kws)
    assert pts > 0


def test_recency_table_honest():
    assert recency_points("2 hours ago")[0] == 15.0
    assert recency_points("Just now")[0] == 15.0
    assert recency_points("3 days ago")[0] == 12.0
    assert recency_points("1 week ago")[0] == 7.0
    assert recency_points("2 weeks ago")[0] == 7.0
    # the old bugs: '30+ days' scored as fresh-day, unknown beat 'week'
    assert recency_points("30+ days ago")[0] == 2.0
    assert recency_points("Over 30 days ago")[0] == 2.0
    assert recency_points("1 month ago")[0] == 2.0
    assert recency_points("")[0] == 2.0
    # unknown age must NOT beat a week-old posting anymore
    assert recency_points("")[0] < recency_points("1 week ago")[0]


def test_junk_title_penalty():
    job = {"title": "URGENT! NOW HIRING - Multiple Openings!",
           "description": JD, "posted": "today"}
    base = {"title": "Help Desk Technician", "description": JD,
            "posted": "today"}
    s_junk, d_junk = score_job(job, CFG, [])
    s_base, _ = score_job(base, CFG, [])
    assert "junk" in d_junk
    assert s_junk == pytest.approx(max(0.0, s_base - 10))
    assert JUNK_RE.search("Walk-In Hiring Event This Tuesday")
    assert not JUNK_RE.search("IT Support Specialist")


# ------------------------------------------------------------ score_job

def _job(title="IT Support Specialist", posted="today", desc=JD):
    return {"title": title, "description": desc, "posted": posted}


def test_score_job_returns_none_for_thin_descriptions():
    assert score_job(_job(desc="too short"), CFG, []) is None


def test_score_job_component_detail():
    score, detail = score_job(_job(), CFG, ["help desk", "active directory"])
    assert 0 <= score <= 100
    for fragment in ("skills", "title", "resume", "fresh"):
        assert fragment in detail


def test_score_job_relevant_beats_irrelevant():
    good, _ = score_job(_job(), CFG, ["help desk", "active directory",
                                      "windows"])
    bad, _ = score_job(_job(title="Marketing Coordinator",
                            posted="2 months ago"), CFG,
                       ["help desk", "windows"])
    assert good > bad + 20


# ------------------------------------------------------------ dedupe

def test_dedupe_key_folds_noise():
    a = dedupe_key("Help Desk Technician I", "Acme Corp")
    b = dedupe_key("Help Desk Technician", "Acme Corp.")
    c = dedupe_key("Senior Help Desk Technician", "Acme Corp")
    d = dedupe_key("Help Desk Technician", "Beta LLC")
    assert a == b == c
    assert a != d


def test_dedupe_queue_keeps_best_copy():
    def row(jid, title, score):
        return {"job_id": jid, "title": title, "company": "Acme Corp",
                "score": score}
    candidates = [row("new1", "Help Desk Technician", 90),
                  row("new2", "Help Desk Technician II", 61),
                  row("new3", "SOC Analyst", 70)]
    existing = [row("old1", "SOC Analyst", 55)]
    keep, dupes = dedupe_queue(candidates, existing)
    assert [r["job_id"] for r in keep] == ["new1"]       # best copy wins
    dup_map = {r["job_id"]: kept for r, kept in dupes}
    assert dup_map == {"new2": "new1", "new3": "old1"}


# ------------------------------------------------------------ queue order

def test_queue_ties_resolve_fresh_first(tmp_path):
    from core.storage import create_connection, mark, upsert_job
    conn = create_connection(tmp_path / "q.db")
    for jid, disc in (("old", "2026-11-01T10:00:00+00:00"),
                      ("new", "2026-11-05T10:00:00+00:00")):
        upsert_job(conn, {"job_id": jid, "title": jid, "company": "X",
                          "description": "word " * 30,
                          "discovered_at": disc})
        conn.execute(
            "UPDATE jobs SET status='queued', score=75.0, "
            "discovered_at=? WHERE job_id=?", (disc, jid))
        conn.commit()
    from core.storage import get_jobs
    top = get_jobs(conn, "queued", limit=1)[0]["job_id"]
    assert top == "new"       # equal score -> newest discovery first
    conn.close()
