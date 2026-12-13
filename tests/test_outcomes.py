"""Tests for the post-submission outcome feedback loop."""
from core.storage import create_connection, mark, upsert_job
from core.outcomes import (
    apply_outcomes,
    conversion_report,
    fuzzy_match_job,
    job_id_from_url,
    match_outcome,
    print_report,
    score_band_report,
    suggestions,
)


def test_match_outcome_priority():
    assert match_outcome("Resume viewed") == "viewed"
    assert match_outcome("Not proceeding with your application") == "rejected"
    assert match_outcome("Reviewed") == "viewed"
    assert match_outcome("Not Selected") == "rejected"
    assert match_outcome("You have an interview") == "interview"
    # strongest signal wins even when a weaker phrase is also present
    assert match_outcome("Resume viewed - not proceeding") == "rejected"
    assert match_outcome("Application submitted") is None
    assert match_outcome("") is None


def test_job_id_from_url():
    assert job_id_from_url(
        "https://www.linkedin.com/jobs/view/1234567890/") == "1234567890"
    assert job_id_from_url("https://x/jobs/postings/42") == "42"
    assert job_id_from_url("https://joinhandshake.com/employers/x") is None


def _applied_db(tmp_path):
    conn = create_connection(tmp_path / "o.db")
    upsert_job(conn, {"job_id": "111", "title": "IT Support Specialist",
                      "company": "Acme Corp"})
    upsert_job(conn, {"job_id": "222", "title": "Help Desk Technician",
                      "company": "Beta LLC"})
    mark(conn, "111", "applied")
    mark(conn, "222", "applied")
    return conn


def test_fuzzy_match_prefers_exact_id(tmp_path):
    conn = _applied_db(tmp_path)
    row = fuzzy_match_job(conn, "Totally Different", "Nope Corp",
                          job_id="222")
    assert row is not None and row["job_id"] == "222"
    row = fuzzy_match_job(conn, "IT support specialist", "Acme")
    assert row is not None and row["job_id"] == "111"
    assert fuzzy_match_job(conn, "Underwater Welder", "Pacific") is None


def test_apply_outcomes_updates_and_protects(tmp_path):
    conn = _applied_db(tmp_path)
    items = [
        {"job_id": "111", "title": "IT Support Specialist",
         "company": "Acme Corp", "status_text": "Resume viewed"},
        # fuzzy match by title+company, no id
        {"title": "Help Desk Technician", "company": "Beta LLC",
         "status_text": "Not proceeding with your application"},
        # unknown job: ignored
        {"title": "Chef", "company": "Kitchen", "status_text": "Reviewed"},
    ]
    out = apply_outcomes(conn, items, log=lambda m: None)
    assert out == {"cards": 3, "matched": 2, "updated": 2, "kept_stronger": 0}

    rows = {r["job_id"]: r["outcome"] for r in
            conn.execute("SELECT job_id, outcome FROM jobs")}
    assert rows["111"] == "viewed"
    assert rows["222"] == "rejected"

    # 'viewed' after 'rejected' must not downgrade
    out = apply_outcomes(conn, [
        {"job_id": "222", "title": "Help Desk Technician",
         "company": "Beta LLC", "status_text": "Resume viewed"}],
        log=lambda m: None)
    assert out["updated"] == 0 and out["kept_stronger"] == 1
    rows = {r["job_id"]: r["outcome"] for r in
            conn.execute("SELECT job_id, outcome FROM jobs")}
    assert rows["222"] == "rejected"
    conn.close()


def test_conversion_report_by_group(tmp_path):
    conn = create_connection(tmp_path / "c.db")
    def add(jid, title, grp):
        upsert_job(conn, {"job_id": jid, "title": title, "company": "X"})
        mark(conn, jid, "applied")
        conn.execute("UPDATE jobs SET search_group=? WHERE job_id=?",
                     (grp, jid))
        conn.commit()
    add("1", "a", "IT Support")
    add("2", "b", "IT Support")
    add("3", "c", "SOC Analyst")
    conn.execute("UPDATE jobs SET outcome='viewed' WHERE job_id='1'")
    conn.execute("UPDATE jobs SET outcome='rejected' WHERE job_id='3'")
    conn.commit()

    rows = conversion_report(conn, group_by_search=True)
    by_grp = {r["group"]: r for r in rows}
    assert by_grp["IT Support"]["applied"] == 2
    assert by_grp["IT Support"]["viewed"] == 1
    assert by_grp["SOC Analyst"]["rejected"] == 1
    assert by_grp["SOC Analyst"]["reply_rate"] == 100.0
    conn.close()


def _analytics_db(tmp_path):
    """Two groups, six applied jobs, scores spread across bands:
    'SOC Analyst' converts, 'IT Support' is dead."""
    conn = create_connection(tmp_path / "a.db")
    plan = [
        ("s1", "SOC Analyst", 80, "viewed"),
        ("s2", "SOC Analyst", 72, "interview"),
        ("s3", "SOC Analyst", 65, "rejected"),
        ("s4", "SOC Analyst", 68, None),
        ("i1", "IT Support", 30, None),
        ("i2", "IT Support", 35, None),
        ("i3", "IT Support", 28, None),
        ("i4", "IT Analyst", 20, None),
        ("i5", "IT Analyst", 22, None),
    ]
    for jid, grp, score, outcome in plan:
        upsert_job(conn, {"job_id": jid, "title": f"t {jid}",
                          "company": "X", "source": grp})
        mark(conn, jid, "queued")
        conn.execute("UPDATE jobs SET score=? WHERE job_id=?", (score, jid))
        mark(conn, jid, "applied")
        if outcome:
            conn.execute("UPDATE jobs SET outcome=? WHERE job_id=?",
                         (outcome, jid))
    conn.commit()
    return conn


def test_score_band_report(tmp_path):
    conn = _analytics_db(tmp_path)
    bands = score_band_report(conn)
    by_band = {b["band"]: b for b in bands}
    assert by_band["75-100"]["applied"] == 1
    assert by_band["60-75"]["applied"] == 3
    assert by_band["60-75"]["harvested"] == 2      # s2, s3
    assert by_band["0-30"]["applied"] == 3         # i3, i4, i5
    assert by_band["0-30"]["view_rate"] == 0.0
    conn.close()


def test_suggestions_flag_dead_search_and_winner(tmp_path):
    conn = _analytics_db(tmp_path)
    # SOC converts (viewed+interview+rejected), IT Support is dead
    tips = suggestions(conn, min_applied=3)
    joined = " | ".join(tips)
    assert "SOC Analyst" in joined and "converts best" in joined
    assert "IT Support" in joined
    assert "tighten its keywords or drop the search" in joined
    conn.close()


def test_suggestions_silent_without_harvested_outcomes(tmp_path):
    conn = _analytics_db(tmp_path)
    conn.execute("UPDATE jobs SET outcome=NULL")
    conn.commit()
    assert suggestions(conn, min_applied=3) == []
    conn.close()


def test_print_report_renders_all_sections(tmp_path):
    conn = _analytics_db(tmp_path)
    lines = []
    print_report(conn, log=lines.append)
    assert not any(line.startswith("SUGGESTION") for line in lines)
    conn.execute("UPDATE jobs SET applied_at='2020-01-01T10:00:00+00:00'")
    lines.clear()
    print_report(conn, log=lines.append, min_applied=3)
    text = "\n".join(lines)
    assert "Conversion by search group" in text
    assert "Score bands" in text
    assert "SUGGESTION" in text
    conn.close()
