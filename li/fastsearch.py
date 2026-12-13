"""Fast job collection via LinkedIn's guest endpoints.

The rendered results page costs ~20-40s per page (load, scroll the
virtualized list, harvest) and every new job another ~10s for its detail
page. The same data is available as tiny HTML fragments from two public
endpoints (what LinkedIn's own "see more" button calls), fetched through
the shared browser's network stack (same TLS/UA fingerprint):

- listings: /jobs-guest/jobs/api/seeMoreJobPostings/search?<same params>
- details:  /jobs-guest/jobs/api/jobPosting/{job_id}

Cards are parsed by stable anchors (data-entity-urn ids, base-search-card
classes). Fetches run as ONE sequential stream through a global rate gate
(~0.6 req/s + jitter): a live test showed parallel guest streams from one
IP get throttled (429/999) within seconds, and a later live test showed
sustained ~2 req/s ALSO trips it within a sweep -- LinkedIn's abuse
throttle keys on volume, not just concurrency. On a block we back off,
retry once, cool down, then fall back to the classic browser path
(search.search_source) for that source -- unless the browser path fails
to load too, which means the throttle is IP/account-level: then the
sweep stops and the standard search hold is armed.
"""
import html as html_mod
import random
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from . import safety, storage
from .search import JOB_VIEW_URL

ROOT = Path(__file__).resolve().parent.parent
GUEST_SEARCH = ("https://www.linkedin.com/jobs-guest/jobs/api/"
                "seeMoreJobPostings/search")
GUEST_JOB = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{jid}"

MIN_GAP = 1.1             # global rate cap for guest fetches; 0.45
                          # (~2 req/s) sustained is what tipped LinkedIn
                          # into an IP-level 429 (Nov 2026)
JITTER = (0.35, 0.85)     # extra human-ish pause per request
SOURCE_GAP = (2.0, 5.0)   # pause between keyword sources
BLOCK_BACKOFF = (5.0, 12.0)    # wait before the one retry
BLOCK_COOLDOWN = (20.0, 40.0)  # let LinkedIn's throttle window lift
BACKFILL_LIMIT = 80       # missing-description jobs enriched per window
BACKFILL_SKIP_QUEUED = 40  # queue this full -> skip enriching entirely
BACKFILL_MIN_INTERVAL = 6 * 3600  # once per process window: the pipeline
                          # calls run_fast per 3-source chunk, and a
                          # backfill per chunk (~17 x 150 fetches) is a
                          # large share of the volume that got us walled
RUN_FETCH_BUDGET = 800    # guest fetches per ~6h window: a clean sweep
                          # used to push 2000+ requests in one morning --
                          # no human does that, and LinkedIn agrees
BREATHER = (15.0, 45.0)   # every few sources: put the phone down for a
BREATHER_EVERY = (4, 6)   # moment -- constant metronomic pacing is a
                          # bot signature even at a low rate

# Browser-fail streak is module state, not a local: the interleaved
# pipeline calls run_fast/_run_stream once per 3-source chunk, so any
# per-sweep counter resets before it can reach a threshold -- the exact
# hole that let a throttled run keep poking LinkedIn every ~90s through
# all 17 chunks of a sweep. Time-decayed so a stale streak from a
# previous day can't arm a hold on a clean morning.
_browser_fail_state = {"streak": 0, "at": 0.0}
_backfill_ran_at = 0.0
_fetch_meter = {"used": 0, "at": 0.0}


def _meter_fetch():
    """Count one guest fetch against the per-window budget."""
    now = time.time()
    if now - _fetch_meter["at"] > 6 * 3600:
        _fetch_meter["used"] = 0     # new window: budget resets
    _fetch_meter["at"] = now
    _fetch_meter["used"] += 1


def _budget_left(log=None) -> bool:
    if _fetch_meter["used"] < RUN_FETCH_BUDGET:
        return True
    if log:
        log(f"guest fetch budget used ({_fetch_meter['used']}/"
            f"{RUN_FETCH_BUDGET}) -- resting until the next window")
    return False

# ---------------------------------------------------------------- parsing
_TAGS = re.compile(r"<[^>]+>")
_URN = re.compile(r"urn:li:jobPosting:(\d+)")
_TITLE_H3 = re.compile(r"base-search-card__title[^>]*>(.*?)</h3>",
                       re.I | re.S)
_SR_ONLY = re.compile(r'<span class="sr-only">\s*(.*?)\s*</span>',
                      re.I | re.S)
_SUBTITLE = re.compile(r"base-search-card__subtitle[^>]*>(.*?)</h4>",
                       re.I | re.S)
_LOC = re.compile(r"job-search-card__location[^>]*>(.*?)</span>",
                  re.I | re.S)
_DATE = re.compile(r"job-search-card__listdate[^>]*>(.*?)</time>",
                   re.I | re.S)
_SAL_CARD = re.compile(r"job-search-card__salary-info[^>]*>(.*?)</span>",
                       re.I | re.S)
_EA_LABEL = re.compile(r"job-search-card__easy-apply-label", re.I)

_D_TITLE = re.compile(r"top-card-layout__title[^>]*>(.*?)</h2>",
                      re.I | re.S)
_D_COMPANY = re.compile(r"topcard__org-name-link[^>]*>(.*?)</a>",
                        re.I | re.S)
_D_LOC = re.compile(r"topcard__flavor--bullet[^>]*>(.*?)</span>",
                    re.I | re.S)
_D_DESC = re.compile(r"show-more-less-html__markup[^>]*>(.*?)</div>",
                     re.I | re.S)
_D_APPLICANTS = re.compile(r"([\d,]+)\s*[a-z]*\s*applicants", re.I)
_D_EA = re.compile(r"easy\s*apply", re.I)
_SALARY = re.compile(r"\$[\d,.]+\s*[-/]\s*\$?[\d,.]+\s*(?:/|\bper\b)?\s*"
                     r"(?:hr|hour|mo|month|yr|year)", re.I)


def _grp(rx, s: str) -> str:
    m = rx.search(s or "")
    return m.group(1) if m else ""


def _flat(s: str) -> str:
    """Tag-free single-line text (titles, companies, short fields)."""
    return re.sub(r"\s+", " ",
                  html_mod.unescape(_TAGS.sub(" ", s or ""))).strip()


def _html_to_text(s: str) -> str:
    """Tag-free text that keeps rough paragraph/bullet structure for the
    description (triage matches keywords against it)."""
    s = re.sub(r"(?i)</(p|li|h[1-6]|div|tr)>", "\n", s or "")
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)<li[^>]*>", " - ", s)
    s = _TAGS.sub(" ", s)
    s = html_mod.unescape(s)
    lines = (re.sub(r"[ \t]+", " ", ln).strip() for ln in s.splitlines())
    return "\n".join(ln for ln in lines if ln)


def parse_cards(fragment: str, easy_only: bool = True) -> list[dict]:
    """Job cards from a guest listing fragment; same keys the browser
    path's _collect_cards produces."""
    out, seen = [], set()
    urns = list(_URN.finditer(fragment or ""))
    for k, m in enumerate(urns):
        jid = m.group(1)
        if not jid.isdigit() or jid in seen:
            continue
        end = urns[k + 1].start() if k + 1 < len(urns) else len(fragment)
        blk = fragment[m.start():end]
        seen.add(jid)
        out.append({
            "job_id": jid,
            "title": _flat(_grp(_TITLE_H3, blk)) or _flat(_grp(_SR_ONLY, blk)),
            "company": _flat(_grp(_SUBTITLE, blk)),
            "location": _flat(_grp(_LOC, blk)),
            "posted": _flat(_grp(_DATE, blk)),
            "salary": _flat(_grp(_SAL_CARD, blk)),
            # truthful label only: force-labeling every card Easy Apply
            # (the old `or easy_only`) let external-ATS jobs into the
            # queue disguised, where they died as false 'no apply button'
            # skips and burned the throttle-halt streak
            "easy_apply": bool(_EA_LABEL.search(blk)),
            "url": JOB_VIEW_URL.format(job_id=jid),
        })
    return out


def parse_details(fragment: str, job: dict) -> dict:
    """Enrich a card from a guest jobPosting fragment (same keys the
    browser path's _fetch_details fills, minus the login-only states)."""
    out = dict(job)
    t = _flat(_grp(_D_TITLE, fragment))
    if t:
        out["title"] = t
    c = _flat(_grp(_D_COMPANY, fragment))
    if c:
        out["company"] = c
    loc = _flat(_grp(_D_LOC, fragment))
    if loc:
        out["location"] = loc
    desc = _html_to_text(_grp(_D_DESC, fragment))
    if desc:
        out["description"] = re.sub(r"^About the job\s*", "", desc,
                                    flags=re.I)[:20000]
    m = _D_APPLICANTS.search(fragment or "")
    if m:
        out["applicants"] = m.group(1)
    m = _SALARY.search(_flat((out.get("salary") or "") + " "
                             + (fragment or "")))
    if m:
        out["salary"] = m.group(0)
    if _D_EA.search(fragment or ""):
        out["easy_apply"] = True
    return out


# ---------------------------------------------------------------- fetching
def listing_url(page_url: str, start: int) -> str:
    """Guest listing URL carrying the same filters as the results page."""
    q = {k: v[0] for k, v in parse_qs(urlsplit(page_url).query).items()}
    q["start"] = str(start)
    return GUEST_SEARCH + "?" + urlencode(q)


def make_fetch(request_ctx):
    """fetch(url) -> (status, text) where status is ok | blocked | error.
    Every request passes the global rate gate plus a small jitter."""
    def fetch(url: str) -> tuple[str, str]:
        safety.fetch_gate_wait(MIN_GAP)
        _meter_fetch()
        try:
            r = request_ctx.get(url, timeout=20000)
            status, text = r.status, r.text()
        except Exception as e:
            return "error", f"{type(e).__name__}: {str(e)[:80]}"
        time.sleep(random.uniform(*JITTER))
        low = (text or "")[:600].lower()
        if status in (429, 999) or "authwall" in low \
                or "verify you are human" in low or "challenge page" in low:
        # NOTE: no bare "challenge" substring -- it appears in
        # routine postings ("a challenging role") and misreads
        # those fetches as throttle walls
            return "blocked", text or ""
        if status != 200:
            return "error", text or ""
        return "ok", text or ""
    return fetch


def collect_source(conn, fetch, source: str, url: str, cfg: dict,
                   applied: set, known: set, log=print) -> tuple[dict, str]:
    """One keyword source via guest fragments. Returns (counters, status);
    status 'blocked' tells the caller to fall back to the browser path.
    `known` is the DB's job_id set (mutated: new ids are added) so the
    card loop costs no per-row SELECT, and same-run duplicates across
    sources skip their detail fetch entirely."""
    counters = {"cards": 0, "new": 0, "refreshed": 0, "skipped_applied": 0}
    max_pages = int(cfg.get("search", {}).get("max_pages_per_search", 2))
    stop_known = int(cfg.get("search", {}).get("stop_on_known_pages", 2))
    easy_only = bool(cfg.get("search", {}).get("easy_apply_only", True))
    start = 0
    consecutive_known = 0
    for pg in range(max_pages):
        safety.check_kill_switch()
        status, frag = fetch(listing_url(url, start))
        if status == "blocked":
            log(f"  [{source}] page {pg + 1}: rate-limited -- backing off")
            time.sleep(random.uniform(*BLOCK_BACKOFF))
            status, frag = fetch(listing_url(url, start))
            if status == "blocked":
                return counters, "blocked"
        if status != "ok":
            log(f"  [{source}] page {pg + 1}: {status} -- stopping source")
            return counters, "ok"
        cards = parse_cards(frag, easy_only)
        if not cards:
            break  # end of results
        counters["cards"] += len(cards)
        new_here = 0
        page_rows: list[dict] = []
        try:
            for job in cards:
                safety.check_kill_switch()
                if job["job_id"] in applied:
                    counters["skipped_applied"] += 1
                    continue
                if job["job_id"] in known:
                    counters["refreshed"] += 1
                    continue
                dstatus, dfrag = fetch(GUEST_JOB.format(jid=job["job_id"]))
                if dstatus == "blocked":
                    time.sleep(random.uniform(*BLOCK_BACKOFF))
                    dstatus, dfrag = fetch(
                        GUEST_JOB.format(jid=job["job_id"]))
                    if dstatus == "blocked":
                        # keep the card (description-less) so the next
                        # run's backfill finishes it instead of losing it
                        page_rows.append(dict(job, source=source))
                        known.add(job["job_id"])
                        raise _Blocked()
                detailed = parse_details(dfrag, job) if dstatus == "ok" \
                    else dict(job)  # apply stage enriches later
                detailed["source"] = source
                page_rows.append(detailed)
                known.add(job["job_id"])
                new_here += 1
        except _Blocked:
            counters["new"] += storage.upsert_jobs(conn, page_rows)
            return counters, "blocked"
        counters["new"] += storage.upsert_jobs(conn, page_rows)
        log(f"  [{source}] page {pg + 1}: {len(cards)} cards, "
            f"{new_here} new, {counters['refreshed']} known")
        # repeat runs: once deeper pages stop producing anything new, this
        # keyword is exhausted -- stop paging it (configurable; 0 = never)
        consecutive_known = consecutive_known + 1 if new_here == 0 else 0
        if stop_known and consecutive_known >= stop_known:
            log(f"  [{source}] {stop_known} all-known pages -- keyword "
                "exhausted")
            break
        start += len(cards)   # guest pages vary (10-25); follow actual size
    return counters, "ok"


class _Blocked(Exception):
    pass


def _merge(dst: dict, src: dict):
    for k, v in (src or {}).items():
        dst[k] = dst.get(k, 0) + v


def backfill_descriptions(conn, fetch, log=print) -> int:
    """Fetch guest details for discovered jobs whose description is
    missing/too short to score -- without one they can never be queued
    (30% of the DB at one point). Returns how many were filled."""
    rows = conn.execute(
        """SELECT job_id, title, company FROM jobs
           WHERE status = 'discovered'
             AND (description IS NULL OR length(description) < 80)
           ORDER BY discovered_at LIMIT ?""", (BACKFILL_LIMIT,)).fetchall()
    filled = 0
    for r in rows:
        safety.check_kill_switch()
        if not _budget_left(log):
            break
        status, frag = fetch(GUEST_JOB.format(jid=r["job_id"]))
        if status == "blocked":
            log(f"  backfill: blocked after {filled} fills -- stopping for "
                "this run")
            break
        if status != "ok":
            continue
        d = parse_details(frag, {"job_id": r["job_id"], "title": r["title"],
                                 "company": r["company"], "location": "",
                                 "posted": "", "salary": "",
                                 "easy_apply": False, "url": ""})
        desc = d.get("description") or ""
        if len(desc) < 80:
            continue   # fragment had nothing usable
        conn.execute(
            """UPDATE jobs SET description = ?,
               title = COALESCE(NULLIF(?, ''), title),
               company = COALESCE(NULLIF(?, ''), company),
               applicants = COALESCE(?, applicants),
               salary = COALESCE(NULLIF(?, ''), salary)
               WHERE job_id = ?""",
            (desc, d.get("title") or "", d.get("company") or "",
             d.get("applicants"), d.get("salary") or "", r["job_id"]))
        filled += 1
        if filled % 25 == 0:
            conn.commit()
            log(f"  backfill: {filled}/{len(rows)} descriptions filled")
    conn.commit()
    return filled


def _note_browser_load(c: dict) -> int:
    """Record whether a browser-path source loaded, in module state that
    survives across the pipeline's per-chunk calls. Returns the current
    consecutive-failure streak."""
    now = time.time()
    if now - _browser_fail_state["at"] > 1800:
        _browser_fail_state["streak"] = 0
    _browser_fail_state["at"] = now
    _browser_fail_state["streak"] = \
        _browser_fail_state["streak"] + 1 if c.get("load_failed") else 0
    return _browser_fail_state["streak"]


def _run_stream(conn, sources, cfg, applied, known, fetch, fallback_page,
                log) -> dict:
    """Sequential guest collection over `sources`: browser fallback per
    blocked source, escalating cooldowns to let throttles lift, and once
    the browser path fails to load too the sweep stops and the standard
    search hold is armed -- hammering a walled account with doomed page
    loads only extends the block."""
    from . import search
    totals: dict = {}
    blocks = 0
    fast_ok = True
    since_break, next_break = 0, random.randint(*BREATHER_EVERY)
    for i, (source, url) in enumerate(sources):
        safety.check_kill_switch()
        if not _budget_left(log):
            totals["sources_deferred"] = len(sources) - i
            break
        if i:
            time.sleep(random.uniform(*SOURCE_GAP))
            since_break += 1
            if since_break >= next_break:
                since_break = 0
                next_break = random.randint(*BREATHER_EVERY)
                pause = random.uniform(*BREATHER)
                log(f"  [{source}] breather -- pausing {pause:.0f}s")
                time.sleep(pause)
        if fast_ok:
            c, st = collect_source(conn, fetch, source, url, cfg, applied,
                                   known, log=log)
            if st == "blocked":
                blocks += 1
                cooldown = random.uniform(*BLOCK_COOLDOWN) * blocks
                log(f"guest path blocked on {source} -- cooling down "
                    f"{cooldown:.0f}s, then browser fallback")
                time.sleep(cooldown)
                if fallback_page is not None:
                    bc = search.search_source(
                        conn, fallback_page, source, url, cfg, applied,
                        known=known)
                    _merge(c, bc)
                if blocks >= 3:
                    fast_ok = False
                    log("repeated blocks -- browser path for the remaining "
                        "sources this run")
            else:
                blocks = 0
        else:
            c = search.search_source(conn, fallback_page, source, url, cfg,
                                     applied, known=known) \
                if fallback_page is not None else {}
        if c.get("logged_out"):
            log(f"session lost on {source} -- stopping this sweep "
                "(re-login needed)")
            totals["logged_out"] = 1
            _merge(totals, c)
            break
        # A results page that fails to LOAD (429/authwall-level failure,
        # not an empty result set) on the logged-in browser means the
        # throttle is IP/account-level, not guest-endpoint-only. Two in
        # a row (sticky across chunks) -> stop and hold.
        if _note_browser_load(c) >= 2:
            deferred = len(sources) - i - 1
            until = safety.note_search_block()
            log(f"browser path also blocked -- stopping this sweep with "
                f"{deferred} source(s) left for a later run; search now "
                f"holds until {until[:16].replace('T', ' ')} UTC")
            totals["sources_deferred"] = deferred
            _merge(totals, c)
            break
        _merge(totals, c)
    else:
        if blocks == 0:
            safety.clear_search_block()
            _browser_fail_state["streak"] = 0
    return totals


# ---------------------------------------------------------------- entry
def run_fast(conn, sources, cfg, page, log=print) -> dict:
    """Fast collection for `sources` (list of (source, url)). Feed /
    collection sources use the rendered browser path on `page`; keyword
    searches go through the guest endpoints as one paced stream."""
    global _backfill_ran_at
    t0 = time.time()
    from . import search
    kw = [(s, u) for s, u in sources if "keywords=" in u]
    feeds = [(s, u) for s, u in sources if "keywords=" not in u]
    applied = storage.applied_ids(conn)
    known = storage.known_job_ids(conn)
    totals = {"sources": len(sources), "cards": 0, "new": 0, "refreshed": 0,
              "skipped_applied": 0, "applied_seen": 0, "closed": 0}
    log(f"fast search: {len(kw)} keyword sources via guest endpoints "
        f"+ {len(feeds)} feed source(s) via browser")

    for source, url in feeds:
        safety.check_kill_switch()
        _merge(totals, search.search_source(conn, page, source, url, cfg,
                                            applied, known=known))
    if kw:
        # Guest endpoints are logged-out endpoints: fetch them from a
        # clean context of the same browser (same TLS/UA fingerprint and
        # IP) so the request volume is not also tied to the logged-in
        # account's cookies. Falls back to the session context if the
        # browser refuses a second context.
        guest_ctx = None
        try:
            br = getattr(page.context, "browser", None)
            if callable(br):
                br = br()
            if br is not None:
                guest_ctx = br.new_context()
            fetch = make_fetch((guest_ctx or page.context).request)
        except Exception:
            guest_ctx = None
            fetch = make_fetch(page.context.request)
        try:
            _merge(totals, _run_stream(conn, kw, cfg, applied, known,
                                       fetch, page, log=log))
            # enrich jobs that could never score without a description --
            # but only once per process window (the pipeline calls this
            # per chunk) and never while the apply queue is already full
            queued = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status IN "
                "('queued', 'applying')").fetchone()[0]
            if queued >= BACKFILL_SKIP_QUEUED:
                log(f"backfill skipped: {queued} jobs already queued")
                totals["backfilled"] = 0
            elif time.time() - _backfill_ran_at < BACKFILL_MIN_INTERVAL:
                totals["backfilled"] = 0
            else:
                _backfill_ran_at = time.time()
                totals["backfilled"] = backfill_descriptions(conn, fetch,
                                                             log=log)
        finally:
            if guest_ctx is not None:
                try:
                    guest_ctx.close()
                except Exception:
                    pass
    log(f"fast search done in {time.time() - t0:.0f}s: {totals['new']} new, "
        f"{totals['refreshed']} known, {totals['cards']} cards, "
        f"{totals.get('backfilled', 0)} backfilled")
    return totals
