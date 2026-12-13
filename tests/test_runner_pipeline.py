"""Regression: run_all must not deadlock on its own lock.

The interleaved pipeline used to re-acquire the run lock its caller
already held -- a process always sees its own live PID in the lock file,
so every supervisor run_all died instantly with 'data/.lock is held'.
"""
import pytest


@pytest.fixture
def runner(tmp_path, monkeypatch):
    import li.browser as lb
    import li.runner as lr
    import li.safety as lsafety
    import li.search as lsearch
    import li.storage as lstorage
    import li.triage as ltriage
    from core.storage import create_connection

    conn = create_connection(tmp_path / "t.db")
    monkeypatch.setattr(lstorage, "connect", lambda: conn)
    monkeypatch.setattr(lsafety, "LOCK_FILE", tmp_path / "t.lock")
    monkeypatch.setattr(lsafety, "STOP_FILE", tmp_path / "t.stop")
    monkeypatch.setattr(lsafety, "SEARCH_BLOCK_FILE", tmp_path / "t.block")
    monkeypatch.setattr(lsearch, "sources_list",
                        lambda cfg: [("kw1", "u1"), ("kw2", "u2"),
                                     ("kw3", "u3"), ("kw4", "u4")])
    monkeypatch.setattr(lsearch, "run",
                        lambda *a, **k: {"new": 0})
    monkeypatch.setattr(ltriage, "run", lambda *a, **k: {"scored": 0})
    monkeypatch.setattr(lb, "open_session", lambda: (None, None, object()))
    monkeypatch.setattr(lb, "close_session", lambda pw, ctx: None)
    monkeypatch.setattr(lb, "ensure_logged_in",
                        lambda page, log=None, challenge_wait=0: True)
    r = lr.Runner()
    monkeypatch.setattr(r, "_apply_dispatch", lambda *a, **k: None)
    return r, tmp_path / "t.lock"


def test_run_all_completes_and_releases_lock(runner):
    r, lock = runner
    # must NOT raise SystemExit('data/.lock is held') -- the caller holds
    # the lock and the pipeline must never try to take it again
    r._execute("run_all", {})
    assert not lock.exists()          # caller released it at the end


def test_run_all_walks_every_chunk(runner, monkeypatch):
    import li.search as lsearch
    r, _ = runner
    seen = []
    monkeypatch.setattr(lsearch, "run",
                        lambda conn, page, cfg, sources=None:
                        seen.append(tuple(sources)) or {"new": 0})
    r._execute("run_all", {})
    # 4 sources with CHUNK=3 -> two search calls: 3 sources + 1 source
    assert [len(s) for s in seen] == [3, 1]


def test_final_sweep_respects_per_run_max(runner, monkeypatch):
    """The chunk loop stops dispatching at opts['max'] -- the final sweep
    used to fire one more batch whenever anything was still queued."""
    import li.search as lsearch
    from core.storage import log_event, mark, upsert_job
    r, _ = runner
    monkeypatch.setattr(lsearch, "sources_list",
                        lambda cfg: [(f"kw{i}", f"u{i}") for i in range(18)])
    conn = r.site.storage.connect()
    for i in range(10):
        upsert_job(conn, {"job_id": f"j{i}", "title": "T", "company": "C"})
        mark(conn, f"j{i}", "queued")

    dispatches = []

    def fake_dispatch(conn, cfg, opts, page=None):
        log_event(conn, "apply_attempt", f"j{len(dispatches)}",
                  opts["run_id"])
        dispatches.append(opts)

    monkeypatch.setattr(r, "_apply_dispatch", fake_dispatch)
    r._execute("run_all", {"max": 5})
    # 5 chunk dispatches fill the budget; the final sweep must not add a 6th
    assert len(dispatches) == 5
    conn.close()


def test_sources_rotate_locations_by_day():
    import time
    import urllib.parse
    import li.search as lsearch

    def used_locations(cfg):
        out = []
        for name, url in lsearch.sources_list(cfg):
            if name == "recommended":
                continue
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            out.append(q["location"][0])
        return out

    two = {"search": {"keyword_groups": {"A": ["Alpha Analyst", "Beta Technician"],
                                          "B": ["Gamma Engineer"]},
                      "locations": ["Washington DC-Baltimore Northern Virginia",
                                    "Virginia, United States"],
                      "location": "United States"}}
    day = time.localtime().tm_yday
    want = [two["search"]["locations"][(day + i) % 2] for i in range(3)]
    # keywords sweep in shuffled order now -- the day/location coverage
    # must hold as a multiset
    assert sorted(used_locations(two)) == sorted(want)

    # one configured location applies to every query; none falls back
    one = {"search": {"keyword_groups": {"A": ["Alpha Analyst"]},
                      "locations": ["Maryland, United States"],
                      "location": "United States"}}
    assert used_locations(one) == ["Maryland, United States"]
    legacy = {"search": {"keyword_groups": {"A": ["Alpha Analyst"]},
                         "location": "United States"}}
    assert used_locations(legacy) == ["United States"]


def test_sweep_aborts_when_browser_also_blocked(tmp_path, monkeypatch):
    """A walled account must not be hammered: once guest AND browser paths
    are both blocked, the sweep stops instead of loading every remaining
    source into an error page."""
    import li.fastsearch as fs
    from li import safety as lsafety
    from core.storage import create_connection

    monkeypatch.setattr(fs.time, "sleep", lambda s: None)
    monkeypatch.setattr(lsafety, "STOP_FILE", tmp_path / "STOP")
    monkeypatch.setattr(lsafety, "SEARCH_BLOCK_FILE", tmp_path / "t.block")
    fs._browser_fail_state.update(streak=0, at=0.0)

    def fetch(url):
        return "blocked", ""

    class DeadPage:
        def goto(self, *a, **k):
            raise RuntimeError("net::ERR_HTTP_RESPONSE_CODE_FAILURE")

    sources = [(f"search:s{i}", "https://x/?keywords=k") for i in range(8)]
    conn = create_connection(tmp_path / "t.db")
    out = fs._run_stream(conn, sources, {"search": {}}, set(), set(),
                         fetch, DeadPage(), log=lambda *a, **k: None)
    # 2 consecutive failed browser fallbacks -> abort; 6 deferred (the
    # old per-sweep counter needed 3 guest blocks + 2 fails and reset
    # every pipeline chunk, so a throttled run ground through all 52
    # sources poking LinkedIn every ~90s)
    assert out.get("sources_deferred") == 6
    assert out.get("load_failed", 0) >= 2
    assert (tmp_path / "t.block").exists()      # hold armed
    conn.close()


def test_browser_fail_streak_survives_across_pipeline_chunks(
        tmp_path, monkeypatch):
    """The interleaved pipeline calls run_fast per 3-source chunk; block
    evidence from one chunk must arm the hold during a later chunk."""
    import li.fastsearch as fs
    from li import safety as lsafety
    from core.storage import create_connection

    monkeypatch.setattr(fs.time, "sleep", lambda s: None)
    monkeypatch.setattr(lsafety, "STOP_FILE", tmp_path / "STOP")
    monkeypatch.setattr(lsafety, "SEARCH_BLOCK_FILE", tmp_path / "t.block")
    fs._browser_fail_state.update(streak=0, at=0.0)

    def fetch(url):
        return "blocked", ""

    class DeadPage:
        def goto(self, *a, **k):
            raise RuntimeError("net::ERR_HTTP_RESPONSE_CODE_FAILURE")

    conn = create_connection(tmp_path / "t.db")
    # chunk 1: one blocked source with a failed fallback -- inconclusive
    # on its own (streak 1), the chunk ends normally
    out1 = fs._run_stream(conn, [("search:a", "https://x/?keywords=k")],
                          {"search": {}}, set(), set(), fetch, DeadPage(),
                          log=lambda *a, **k: None)
    assert not out1.get("sources_deferred")
    assert not (tmp_path / "t.block").exists()
    # chunk 2 (same run, next 3 sources): first failed fallback hits
    # streak 2 -> abort immediately, defer the rest, arm the hold
    out2 = fs._run_stream(
        conn, [(f"search:{c}", "https://x/?keywords=k") for c in "bcd"],
        {"search": {}}, set(), set(), fetch, DeadPage(),
        log=lambda *a, **k: None)
    assert out2.get("sources_deferred") == 2
    assert (tmp_path / "t.block").exists()
    conn.close()


def test_clean_sweep_resets_browser_fail_streak(tmp_path, monkeypatch):
    import li.fastsearch as fs
    import time as t
    from li import safety as lsafety
    from core.storage import create_connection

    monkeypatch.setattr(fs.time, "sleep", lambda s: None)
    monkeypatch.setattr(lsafety, "STOP_FILE", tmp_path / "STOP")
    monkeypatch.setattr(lsafety, "SEARCH_BLOCK_FILE", tmp_path / "t.block")
    fs._browser_fail_state.update(streak=1, at=t.time())

    conn = create_connection(tmp_path / "t.db")

    def fetch(url):
        return "ok", ""        # listing loads fine, zero cards -> end

    class Page:
        def goto(self, *a, **k):
            return None

    fs._run_stream(conn, [("search:a", "https://x/?keywords=k")],
                   {"search": {}}, set(), set(), fetch, Page(),
                   log=lambda *a, **k: None)
    assert fs._browser_fail_state["streak"] == 0
    conn.close()


def test_classic_search_arms_hold_when_page_loads_refused(
        tmp_path, monkeypatch):
    """fast_mode=false sweeps the rendered path directly; two sources in
    a row that fail to LOAD mean LinkedIn is refusing the browser too --
    stop and arm the hold instead of burning through every source."""
    import li.search as lsearch
    from li import safety as lsafety
    from core.storage import create_connection

    monkeypatch.setattr(lsafety, "STOP_FILE", tmp_path / "STOP")
    monkeypatch.setattr(lsafety, "SEARCH_BLOCK_FILE", tmp_path / "t.block")
    lsearch._load_fail_state.update(streak=0, at=0.0)
    monkeypatch.setattr(lsearch, "search_source",
                        lambda *a, **k: {"cards": 0, "new": 0, "refreshed": 0,
                                         "skipped_applied": 0,
                                         "load_failed": 1})
    conn = create_connection(tmp_path / "t.db")
    out = lsearch.run(conn, None, {"search": {"fast_mode": False}},
                      sources=[(f"search:s{i}", "https://x/?keywords=k")
                               for i in range(4)])
    assert out["sources"] == 2                 # stopped on the 2nd failure
    assert out["sources_deferred"] == 2
    assert out["load_failed"] == 2
    assert (tmp_path / "t.block").exists()     # hold armed
    conn.close()


def test_guest_fetch_budget_defers_remaining_sources(tmp_path, monkeypatch):
    """A clean sweep used to push 2000+ guest fetches in one morning --
    the volume signal behind the account-wide 429. Once the per-window
    budget is spent, remaining sources defer to a later run instead."""
    import time as t

    import li.fastsearch as fs
    from li import safety as lsafety
    from core.storage import create_connection

    monkeypatch.setattr(fs.time, "sleep", lambda s: None)
    monkeypatch.setattr(lsafety, "STOP_FILE", tmp_path / "STOP")
    monkeypatch.setattr(lsafety, "SEARCH_BLOCK_FILE", tmp_path / "t.block")
    fs._browser_fail_state.update(streak=0, at=0.0)
    fs._fetch_meter.update(used=fs.RUN_FETCH_BUDGET, at=t.time())

    calls = []

    def fetch(url):
        calls.append(url)
        return "ok", ""

    class Page:
        def goto(self, *a, **k):
            return None

    conn = create_connection(tmp_path / "t.db")
    sources = [(f"search:s{i}", "https://x/?keywords=k") for i in range(5)]
    out = fs._run_stream(conn, sources, {"search": {}}, set(), set(),
                         fetch, Page(), log=lambda *a, **k: None)
    assert out.get("sources_deferred") == 5   # everything deferred ...
    assert calls == []                        # ... and nothing fetched
    conn.close()


def test_guest_keywords_shuffle_but_feed_stays_first():
    import li.search as lsearch
    cfg = {"search": {"keyword_groups": {"A": [f"kw{i}" for i in range(12)]},
                      "location": "United States"}}
    orders = {tuple(s for s, _ in lsearch.sources_list(cfg))
              for _ in range(6)}
    names = [list(o) for o in orders]
    assert all(o[0] == "recommended" for o in names)   # feed leads
    assert len(orders) > 1        # keyword order actually varies


def test_backfill_runs_once_per_process_window(tmp_path, monkeypatch):
    """The pipeline calls run_fast per chunk (17x per sweep); backfilling
    up to 150 jobs each time was a large share of the request volume that
    tripped LinkedIn's IP-level 429."""
    import li.fastsearch as fs
    from li import safety as lsafety
    from core.storage import create_connection

    monkeypatch.setattr(fs, "_backfill_ran_at", 0.0)
    monkeypatch.setattr(fs.time, "sleep", lambda s: None)
    monkeypatch.setattr(lsafety, "STOP_FILE", tmp_path / "STOP")
    monkeypatch.setattr(lsafety, "SEARCH_BLOCK_FILE", tmp_path / "t.block")
    fs._browser_fail_state.update(streak=0, at=0.0)

    calls = []

    def fake_backfill(conn, fetch, log=print):
        calls.append(1)
        return 7

    monkeypatch.setattr(fs, "backfill_descriptions", fake_backfill)
    monkeypatch.setattr(fs, "make_fetch", lambda req: (lambda url: ("ok", "")))

    class Page:
        class context:
            request = None

    conn = create_connection(tmp_path / "t.db")
    kw = [("search:a", "https://x/?keywords=k"),
          ("search:b", "https://x/?keywords=k")]
    out1 = fs.run_fast(conn, kw, {"search": {}}, Page(),
                       log=lambda *a, **k: None)
    out2 = fs.run_fast(conn, kw, {"search": {}}, Page(),
                       log=lambda *a, **k: None)
    assert out1["backfilled"] == 7 and len(calls) == 1
    assert out2["backfilled"] == 0 and len(calls) == 1   # window already used
    conn.close()


def test_search_block_clock_escalates_and_clears(tmp_path, monkeypatch):
    from li import safety as lsafety
    monkeypatch.setattr(lsafety, "SEARCH_BLOCK_FILE", tmp_path / "b.json")
    lsafety.note_search_block()
    assert 150 <= lsafety.search_block_remaining() <= 181   # ~3h hold
    lsafety.note_search_block()                              # active -> escalates
    assert lsafety.search_block_remaining() > 300            # ~6h hold
    lsafety.clear_search_block()
    assert lsafety.search_block_remaining() == 0


def test_search_run_holds_while_throttled(tmp_path, monkeypatch):
    import li.search as lsearch
    from li import safety as lsafety
    monkeypatch.setattr(lsafety, "SEARCH_BLOCK_FILE", tmp_path / "b.json")
    lsafety.note_search_block()
    # must return before touching sources/page/conn
    out = lsearch.run(None, None, {"search": {"fast_mode": True}},
                      sources=[("poison", None)])
    assert out.get("throttled") is True and out.get("cards") == 0
