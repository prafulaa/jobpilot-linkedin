"""Harvest post-submission outcomes from LinkedIn's My Items page.

LinkedIn keeps the truth (resume viewed / not proceeding / interview) on
the applications list; this walks it and records outcomes on our jobs so
scoring and search tuning can finally learn from responses.

Anchors on job-view links (stable) instead of class names (fragile); the
first run dumps the page to data/qa/outcomes_recon_li.html so drifted
layout is a one-look calibration."""
from pathlib import Path

from core.outcomes import apply_outcomes, job_id_from_url

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"

MY_ITEMS_URL = "https://www.linkedin.com/jobs/tracker/"


def _card_text(link) -> str:
    """The link's own text usually carries title/company/status; walk a
    couple of ancestors when it is too thin."""
    for xp in ("self::a", "ancestor::div[1]", "ancestor::div[2]",
               "ancestor::div[3]"):
        try:
            loc = link.locator(f"xpath={xp}")
            if not loc.count():
                continue
            t = (loc.first.inner_text(timeout=800) or "").strip()
            if len(t) > 40:
                return t
        except Exception:
            continue
    return ""


def harvest(page, conn, log=print) -> dict:
    page.goto(MY_ITEMS_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2500)
    items = []
    seen = set()
    # The Job tracker paginates (~10 cards per page); walk Next until it
    # runs out, capped so a layout loop can never spin forever.
    for _page_no in range(30):
        # lazy cards: a few quiet scrolls
        for _ in range(4):
            page.mouse.wheel(0, 1600)
            page.wait_for_timeout(700)
        links = page.locator("a[href*='/jobs/view/']")
        for i in range(min(links.count(), 40)):
            link = links.nth(i)
            try:
                href = link.get_attribute("href") or ""
            except Exception:
                continue
            jid = job_id_from_url(href)
            key = jid or href
            if key in seen:
                continue
            seen.add(key)
            text = _card_text(link)
            if not text:
                continue
            lines = [l.strip() for l in text.splitlines() if l.strip()]
            # first line is the title; company follows a possible
            # ", Verified" badge line; status is any line matching a
            # known state phrase
            title = lines[0] if lines else ""
            rest = [l for l in lines[1:] if not l.startswith(", Verified")]
            company = rest[0] if rest else ""
            items.append({"job_id": jid, "title": title, "company": company,
                          "status_text": text})
        try:
            nxt = page.locator("button[aria-label='Next']")
            if not nxt.count() or nxt.first.is_disabled():
                break
            nxt.first.click(timeout=5000)
            page.wait_for_timeout(2500)
        except Exception:
            break

    try:
        (DATA / "qa").mkdir(parents=True, exist_ok=True)
        (DATA / "qa" / "outcomes_recon_li.html").write_text(
            page.content(), encoding="utf-8")
    except Exception:
        pass

    log(f"outcome cards found: {len(items)}")
    return apply_outcomes(conn, items, log=log)


def report(conn, log=print):
    from core.outcomes import print_report
    return print_report(conn, log=log)
