"""Tests for search-speed changes: bulk upserts, known-id sets, and the
guest-path early-exit on exhausted keywords."""
import pytest

from core.storage import (
    create_connection,
    known_job_ids,
    mark,
    upsert_job,
    upsert_jobs,
)


def test_upsert_jobs_bulk_insert_and_refresh(tmp_path):
    conn = create_connection(tmp_path / "b.db")
    upsert_job(conn, {"job_id": "1", "title": "Old Title",
                      "company": "Acme", "description": "x" * 100,
                      "source": "kw1"})
    n = upsert_jobs(conn, [
        {"job_id": "1", "title": "New Title", "company": "Acme",
         "description": "y" * 100, "source": "kw1"},
        {"job_id": "2", "title": "Fresh", "company": "Beta",
         "description": "z" * 100, "source": "kw2"},
        {"job_id": "2", "title": "Fresh (dup in batch)",
         "company": "Beta", "description": "z" * 100, "source": "kw2"},
    ])
    assert n == 1                      # one new row (id 2 inserted once)
    rows = {r["job_id"]: r for r in conn.execute("SELECT * FROM jobs")}
    assert rows["1"]["title"] == "New Title"     # refreshed
    assert rows["1"]["description"] == "y" * 100
    assert rows["2"]["search_group"] == "kw2"
    assert rows["2"]["status"] == "discovered"
    assert known_job_ids(conn) == {"1", "2"}
    conn.close()


def test_upsert_jobs_empty_and_large_batches(tmp_path):
    conn = create_connection(tmp_path / "b.db")
    assert upsert_jobs(conn, []) == 0
    # >500 rows exercises the parameter-limit chunking
    rows = [{"job_id": str(i), "title": f"j{i}", "company": "C",
             "description": "d" * 100, "source": "kw"} for i in range(1200)]
    assert upsert_jobs(conn, rows) == 1200
    assert len(known_job_ids(conn)) == 1200
    conn.close()


# ---------------------------------------------------------- guest early-exit

class _FakeFetch:
    """Listing pages from a script; detail fetches always succeed."""

    def __init__(self, pages):
        self.pages = pages      # list of card-lists, one per listing call
        self.listing_calls = 0
        self.detail_calls = 0

    def __call__(self, url):
        if "seeMoreJobPostings" in url:
            i = self.listing_calls
            self.listing_calls += 1
            cards = self.pages[i] if i < len(self.pages) else []
            return ("ok", f"PAGE{i}") if cards else ("ok", "")
        self.detail_calls += 1
        return "ok", "DETAILS"


def _card(jid):
    return {"job_id": jid, "title": f"Job {jid}", "company": "Acme",
            "location": "Remote", "posted": "today", "salary": "",
            "easy_apply": True, "url": f"https://x/{jid}"}


CFG = {"search": {"max_pages_per_search": 10, "easy_apply_only": True}}


@pytest.fixture
def wire_parser(monkeypatch):
    """Wire the fake fetch's scripted card pages into the parser."""
    from li import fastsearch as fs

    def wire(fetch):
        def parse(fragment, easy_only=True):
            if not fragment.startswith("PAGE"):
                return []
            i = int(fragment[4:])
            return list(fetch.pages[i]) if i < len(fetch.pages) else []
        monkeypatch.setattr(fs, "parse_cards", parse, raising=False)

    monkeypatch.setattr(fs, "parse_details",
                        lambda frag, job: dict(job, description="d" * 200),
                        raising=False)
    return wire


def test_guest_source_stops_on_all_known_pages(tmp_path, wire_parser):
    conn = create_connection(tmp_path / "s.db")
    # page 0 = new jobs; pages 1,2 = already known; page 3 would be new
    fetch = _FakeFetch([[_card("0-0")], [_card("9-0"), _card("9-1")],
                        [_card("9-2")], [_card("8-0")]])
    wire_parser(fetch)
    known = {"9-0", "9-1", "9-2"}
    counters, status = __import__("li.fastsearch", fromlist=["x"]) \
        .collect_source(conn, fetch, "kw1", "https://x/?keywords=a",
                        CFG, set(), known)
    assert status == "ok"
    assert fetch.listing_calls == 3      # stopped after 2 all-known pages
    assert counters["new"] == 1
    assert counters["refreshed"] == 3    # 2 + 1 known cards on those pages
    assert "0-0" in known                # run-local dup detection works
    conn.close()


def test_guest_source_early_exit_disabled(tmp_path, wire_parser):
    conn = create_connection(tmp_path / "s.db")
    fetch = _FakeFetch([[_card("9-0")]] * 10)
    wire_parser(fetch)
    cfg = {**CFG, "search": {**CFG["search"], "stop_on_known_pages": 0}}
    counters, status = __import__("li.fastsearch", fromlist=["x"]) \
        .collect_source(conn, fetch, "kw1", "https://x/?keywords=a",
                        cfg, set(), {"9-0"})
    assert status == "ok"
    assert fetch.listing_calls == 10     # pages to max_pages when disabled
    conn.close()


def test_guest_source_blocked_mid_page_persists_rows(tmp_path, wire_parser):
    conn = create_connection(tmp_path / "s.db")

    class BlockedDetails:
        pages = [[_card("0-0"), _card("0-1"), _card("0-2")]]
        listing_calls = 0

        def __call__(self, url):
            if "seeMoreJobPostings" in url:
                self.listing_calls += 1
                return "ok", "PAGE0"
            return "blocked", ""          # every detail fetch blocks

    fetch = BlockedDetails()
    wire_parser(fetch)
    counters, status = __import__("li.fastsearch", fromlist=["x"]) \
        .collect_source(conn, fetch, "kw1", "https://x/?keywords=a",
                        CFG, set(), set())
    assert status == "blocked"
    # the blocked card itself landed (description-less) so the next run's
    # backfill finishes it instead of losing the page entirely
    ids = {r[0] for r in conn.execute("SELECT job_id FROM jobs")}
    assert ids == {"0-0"}
    conn.close()
