"""Stage A: collect job postings from LinkedIn keyword searches and the
"recommended for you" feed, then fetch each new job's details.

Cards are collected from the two-pane results page (scrolling the virtualized
list), while details come from the standalone /jobs/view/{id}/ page which is
far more stable than the details pane."""
import random
import re
import time
import urllib.parse

from . import safety, storage

SEARCH_URL = "https://www.linkedin.com/jobs/search/"
RECOMMENDED_URL = "https://www.linkedin.com/jobs/collections/recommended/"
JOB_VIEW_URL = "https://www.linkedin.com/jobs/view/{job_id}/"

# LinkedIn experience-level filter codes (f_E): the reverse mapping is
# only for logging/UI; matching names live in web/index.html.
LEVEL_NAMES = {1: "Internship", 2: "Entry", 3: "Associate",
               4: "Mid-Senior", 5: "Director", 6: "Executive"}

TPR = {"day": "r86400", "week": "r604800", "month": "r2592000"}
SORT = {"recent": "DD", "relevant": "R"}

SCROLL_CONTAINERS = [
    ".jobs-search-results-list",
    ".jobs-search-results",
    ".scaffold-layout__list-container",
]

TITLE_SELECTORS = [
    "a.job-card-list__title",
    ".artdeco-entity-lockup__title span",
    ".artdeco-entity-lockup__title",
    ".job-card-list__title",
    ".base-search-card__title",
]
COMPANY_SELECTORS = [
    ".job-card-container__primary-description",
    ".artdeco-entity-lockup__subtitle",
    ".base-search-card__subtitle",
]
LOCATION_SELECTORS = [
    ".job-card-container__metadata-wrapper span",
    ".job-card-container__metadata-item",
    ".base-search-card__metadata",
]
CARD_ROOT = [
    "div[data-job-id]",
    "li[data-occludable-job-id]",
]

# Standalone job view page: LinkedIn's redesign obfuscated all classes, so
# we anchor on stable ids / aria-labels / the document title instead
# (verified against the live page Oct 2026).
DETAIL_TITLE = ["h1.topcard-layout__title", ".jobs-unified-top-card h1",
                "h1.job-details-jobs-unified-top-card__job-title", "h1"]
DETAIL_COMPANY = [".job-details-jobs-unified-top-card__company-name",
                  ".topcard__org-name-link", ".topcard__flavor--metadata",
                  ".artdeco-entity-lockup__subtitle a",
                  ".artdeco-entity-lockup__subtitle"]
DETAIL_META = [".job-details-jobs-unified-top-card__primary-insight",
               ".topcard__flavor--metadata-2", ".topcard__flavor--metadata"]
DETAIL_DESC = ["div.jobs-description-content__text--m2",
               ".show-more-less-html__markup",
               ".jobs-box__html-content",
               ".jobs-description-content__text"]
APPLY_BUTTONS = ["#jobs-apply-button-id", "button.jobs-apply-button"]


def _first_text(page_or_loc, selectors, timeout=3000) -> str:
    for sel in selectors:
        try:
            loc = page_or_loc.locator(sel)
            if loc.count():
                txt = loc.first.inner_text(timeout=timeout).strip()
                if txt:
                    return txt
        except Exception:
            continue
    return ""


def build_search_url(cfg: dict, keywords: str, start: int, location: str = None) -> str:
    s = cfg["search"]
    params = {
        "keywords": keywords,
        "location": s.get("location", "") if location is None else location,
        "f_TPR": TPR.get(s.get("date_posted", "week"), "r604800"),
        "sortBy": SORT.get(s.get("sort_by", "recent"), "DD"),
        "start": start,
    }
    if s.get("easy_apply_only", True):
        params["f_AL"] = "true"
    if s.get("remote_only"):
        params["f_WT"] = "2"
    if s.get("geoId"):
        params["geoId"] = str(s["geoId"])
    levels = s.get("experience_levels") or []
    if levels:
        # experience filter flows to the guest listing URLs too
        # (fastsearch.listing_url copies every param)
        params["f_E"] = ",".join(str(int(x)) for x in levels)
    return SEARCH_URL + "?" + urllib.parse.urlencode(params)


def _scroll_to_load_all(page, max_rounds: int = 25) -> int:
    """Scroll the (virtualized) results list until the card count is stable."""
    def count():
        for sel in CARD_ROOT:
            n = page.locator(sel).count()
            if n:
                return n
        return 0

    prev, stable = -1, 0
    for _ in range(max_rounds):
        n = count()
        if n == prev:
            stable += 1
            more = page.locator(".infinite-scroller__show-more-button")
            if stable >= 2 and not (more.count() and more.first.is_visible()):
                break
        else:
            stable = 0
        prev = n
        page.evaluate(
            """(selectors) => {
                 let el = null;
                 for (const s of selectors) {
                   el = document.querySelector(s);
                   if (el) break;
                 }
                 if (el) el.scrollTop = el.scrollHeight;
                 window.scrollTo(0, document.body.scrollHeight / 2);
               }""",
            SCROLL_CONTAINERS)
        page.wait_for_timeout(1200)
    return count()


def _collect_cards(page) -> list[dict]:
    cards = []
    root_sel = next((s for s in CARD_ROOT if page.locator(s).count()), None)
    if not root_sel:
        return cards
    loc = page.locator(root_sel)
    for i in range(loc.count()):
        c = loc.nth(i)
        jid = c.get_attribute("data-job-id") or c.get_attribute(
            "data-occludable-job-id") or ""
        jid = jid.strip()
        if not jid or not jid.isdigit():
            continue
        title = _first_text(c, TITLE_SELECTORS, timeout=1500)
        # aria-label carries the clean title without the verified badge
        try:
            link = c.locator("a[href*='/jobs/view/']").first
            aria = link.get_attribute("aria-label", timeout=1500) or ""
            if aria:
                title = aria.strip()
        except Exception:
            pass
        cards.append({
            "job_id": jid,
            "title": title,
            "company": _first_text(c, COMPANY_SELECTORS, timeout=1500),
            "location": _first_text(c, LOCATION_SELECTORS, timeout=1500),
            "url": JOB_VIEW_URL.format(job_id=jid),
        })
    return cards


def _parse_posted(meta_text: str) -> str:
    m = re.search(r"(\d+)\s*(hour|day|week|month)s?\s*ago", meta_text.lower())
    if m:
        return f"{m.group(1)} {m.group(2)}s ago".replace("ss ", "s ")
    if re.search(r"\b(today|just now|hours ago)\b", meta_text.lower()):
        return "today"
    return meta_text.split("·")[0].strip()[:40]


def _fetch_details(page, job: dict) -> dict:
    """Open the standalone job view page and enrich the card data."""
    out = dict(job)
    try:
        page.goto(JOB_VIEW_URL.format(job_id=job["job_id"]),
                  wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(random.uniform(1500, 3000))

        # Title: document title is "Job Title | Company | LinkedIn".
        doc_title = (page.title() or "").strip()
        if doc_title.endswith("| LinkedIn"):
            first = doc_title[:-len("| LinkedIn")].split("|")[0].strip()
            if first:
                out["title"] = first
        elif _first_text(page, DETAIL_TITLE, timeout=1500):
            out["title"] = _first_text(page, DETAIL_TITLE, timeout=1500)

        # Company: aria-label "Company, EDLORE." on the logo/link.
        try:
            comp = page.locator("[aria-label^='Company,']").first
            if comp.count():
                m = re.match(r"Company,\s*(.+?)\.?\s*$",
                             comp.get_attribute("aria-label") or "")
                if m and m.group(1).strip():
                    out["company"] = m.group(1).strip()
        except Exception:
            pass
        if not out.get("company"):
            legacy = _first_text(page, DETAIL_COMPANY, timeout=1500)
            if legacy:
                out["company"] = legacy.strip().split("\n")[0]

        # Description: stable per-job slot id, fallback to primary section.
        desc = ""
        try:
            slot = page.locator(
                f"#JobDetails_AboutTheJob_{job['job_id']}")
            if slot.count():
                desc = slot.first.inner_text(timeout=8000) or ""
        except Exception:
            desc = ""
        if not desc:
            desc = _first_text(page, DETAIL_DESC, timeout=4000)
        if desc:
            out["description"] = re.sub(r"^About the job\s*", "",
                                        desc.strip(), flags=re.I)[:20000]

        # Meta: posted date + applicant count + salary from visible text.
        try:
            body = page.locator("body").inner_text(timeout=5000) or ""
        except Exception:
            body = ""
        head = body[:8000]

        # LinkedIn's own states: applied (by us or by hand) / posting closed.
        if re.search(r"application status\s+application submitted", head,
                     re.I) or re.search(r"you applied on", head, re.I):
            out["_applied_ext"] = True
        if re.search(r"no longer accepting applications", head, re.I):
            out["_closed"] = True

        m = re.search(r"(\d+\+?\s+(?:hour|day|week|month)s?\s+ago)",
                      head, re.I)
        if m:
            out["posted"] = m.group(1)
        m = re.search(r"([\d,]+)\s*[a-z]*\s*applicants", head, re.I)
        if m:
            out["applicants"] = m.group(1)
        m = re.search(r"\$[\d,.]+\s*[-/]\s*\$?[\d,.]+\s*(?:/|\bper\b)?\s*"
                      r"(?:hr|hour|mo|month|yr|year)", head.lower() + " " +
                      (out.get("description") or "")[:3000].lower())
        if m:
            out["salary"] = m.group(0)

        # Easy Apply state: named button (aria "Easy Apply to this job").
        try:
            ea = page.get_by_role(
                "button", name=re.compile(r"easy apply", re.I))
            out["easy_apply"] = ea.count() > 0
        except Exception:
            out["easy_apply"] = bool(out.get("easy_apply"))
    except Exception as e:
        out["_error"] = str(e)[:200]
    return out


def _sources(cfg: dict) -> list[tuple[str, str]]:
    s = cfg["search"]
    locations = [l for l in (s.get("locations") or []) if l] or [s.get("location") or ""]
    # With several locations, each query covers one per day: query i uses
    # locations[(day + i) % n], so n consecutive runs cover every query in
    # every location without multiplying one run's sweep.
    day = time.localtime().tm_yday
    kw_srcs = []
    i = 0
    for group, keywords in s.get("keyword_groups", {}).items():
        for kw in keywords:
            kw_srcs.append((f"search:{kw}",
                            build_search_url(cfg, kw, 0,
                                             location=locations[(day + i) % len(locations)])))
            i += 1
    # sweep keywords in a different random order every day: identical
    # request sequences day after day are a fingerprint, and it also
    # varies which keywords get the freshest attention
    random.shuffle(kw_srcs)
    return [("recommended", RECOMMENDED_URL)] + kw_srcs


def sources_list(cfg: dict) -> list[tuple[str, str]]:
    """All (source, url) pairs -- exposed for the interleaved pipeline."""
    return _sources(cfg)


# Consecutive sources whose results page failed to LOAD (429/authwall,
# not empty results) on the classic path. Module state with time decay:
# the interleaved pipeline sweeps 3 sources per call, so the streak must
# survive between calls; a stale streak must not arm a hold on a new day.
_load_fail_state = {"streak": 0, "at": 0.0}


def _note_load_result(c: dict) -> int:
    now = time.time()
    if now - _load_fail_state["at"] > 1800:
        _load_fail_state["streak"] = 0
    _load_fail_state["at"] = now
    _load_fail_state["streak"] = \
        _load_fail_state["streak"] + 1 if c.get("load_failed") else 0
    return _load_fail_state["streak"]


def run(conn, page, cfg: dict, sources=None) -> dict:
    """Collect jobs into the DB. `sources` limits the sweep to a subset
    (pipeline mode); default = all sources. Returns counters.

    With search.fast_mode (default on) keyword sources are collected via
    LinkedIn's lightweight guest endpoints in parallel worker processes
    (~30-100x faster per page); anything else (the recommended feed) and
    any blocked source fall back to the classic browser path below."""
    hold = safety.search_block_remaining()
    if hold:
        print(f"LinkedIn search is throttled -- holding off for {hold} more "
              "minute(s). Repeated retries extend the block; the next "
              "clean sweep clears the hold.")
        return {"sources": 0, "cards": 0, "new": 0, "refreshed": 0,
                "skipped_applied": 0, "throttled": True}
    applied = storage.applied_ids(conn)
    srcs = _sources(cfg) if sources is None else list(sources)
    if srcs and cfg.get("search", {}).get("fast_mode", True):
        from . import fastsearch
        return fastsearch.run_fast(conn, srcs, cfg, page)
    counters = {"sources": 0, "cards": 0, "new": 0, "refreshed": 0,
                "skipped_applied": 0}
    known = storage.known_job_ids(conn)
    for i, (source, url) in enumerate(srcs):
        counters["sources"] += 1
        c = search_source(conn, page, source, url, cfg, applied,
                          known=known)
        for k, v in c.items():
            counters[k] = counters.get(k, 0) + v
        if c.get("logged_out"):
            print("session lost -- stopping this sweep (re-login needed)")
            break
        if _note_load_result(c) >= 2:
            # the browser itself is being refused (HTTP 429/999): arm the
            # hold instead of loading the remaining sources into errors
            until = safety.note_search_block()
            counters["sources_deferred"] = len(srcs) - i - 1
            print(f"LinkedIn is refusing page loads -- stopping with "
                  f"{counters['sources_deferred']} source(s) left; search "
                  f"holds until {until[:16].replace('T', ' ')} UTC")
            break
    return counters


def search_source(conn, page, source: str, url: str, cfg: dict,
                  applied: set, known: set = None) -> dict:
    """Collect one source by rendering the results page (the classic slow
    path -- also the fallback when the guest endpoints push back)."""
    counters = {"cards": 0, "new": 0, "refreshed": 0, "skipped_applied": 0,
                "applied_seen": 0, "closed": 0}
    max_pages = int(cfg["search"].get("max_pages_per_search", 2))
    consecutive_known = 0
    if known is None:
        known = storage.known_job_ids(conn)

    for pg in range(max_pages):
        safety.check_kill_switch()
        full = url
        if pg > 0:
            # swap, don't append: build_search_url already bakes start=0
            # in, and a second start= makes pagination a silent no-op if
            # the site honors the first occurrence
            from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
            parts = urlsplit(url)
            q = [(k, v) for k, v in parse_qsl(parts.query) if k != "start"]
            q.append(("start", str(pg * 25)))
            full = urlunsplit(parts._replace(query=urlencode(q)))
        try:
            page.goto(full, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2000)
        except Exception as e:
            print(f"  [{source}] page {pg + 1}: load failed ({str(e)[:80]})")
            counters["load_failed"] = 1
            break
        if "/login" in page.url.lower() or "authwall" in page.url.lower():
            print("  Not logged in anymore -- stopping this source.")
            counters["logged_out"] = 1
            return counters
        n_cards = _scroll_to_load_all(page)
        if n_cards == 0:
            break  # no results / end of pagination
        cards = _collect_cards(page)
        counters["cards"] += len(cards)
        new_here = 0
        for job in cards:
            safety.check_kill_switch()   # responsive Stop during search
            if job["job_id"] in applied:
                counters["skipped_applied"] += 1
                continue
            if job["job_id"] in known:
                counters["refreshed"] += 1
                continue  # keep stored description/score
            detailed = _fetch_details(page, job)
            detailed["source"] = source
            if storage.upsert_job(conn, detailed):
                counters["new"] += 1
                new_here += 1
            known.add(job["job_id"])
            if detailed.get("_applied_ext"):
                # LinkedIn shows it as submitted (bot or manual):
                # record it so we never queue or re-apply it
                storage.mark(conn, job["job_id"], "applied",
                             error="already applied (seen on LinkedIn)")
                counters["applied_seen"] += 1
            elif detailed.get("_closed"):
                storage.mark(conn, job["job_id"], "skipped",
                             error="no longer accepting applications")
                counters["closed"] += 1
            safety.inter_page_delay()
        print(f"  [{source}] page {pg + 1}: {n_cards} cards, "
              f"{new_here} new, {counters['refreshed']} known")
        # rendered pages are expensive: stop only after TWO consecutive
        # all-known pages (one can be an overlap blip between keywords)
        consecutive_known = consecutive_known + 1 if new_here == 0 else 0
        if consecutive_known >= 2:
            break
    return counters
