"""Tests for apply-page classification: externals stop faking 'no apply
button' (and the throttle streak), upsell modals get dismissed, and the
guest parser labels easy_apply truthfully."""
import pytest

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright   # noqa: E402

from li import applier as li_applier                     # noqa: E402
from li.fastsearch import parse_cards                    # noqa: E402


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        yield b
        b.close()


@pytest.fixture
def page(browser):
    ctx = browser.new_context()
    p = ctx.new_page()
    p.route("**/*", lambda route: route.abort())
    yield p
    ctx.close()


def load(page, html):
    page.set_content(html, wait_until="domcontentloaded")
    return page


# ---------------------------------------------------- externals classify

def test_external_button_classifies_external(page):
    """An 'Apply' button that is not Easy Apply = company-site posting.
    These used to die as no_apply_button and burned the throttle-halt
    streak; now they route to the Manual queue."""
    load(page, """
      <html><body><h1>Job</h1>
      <div><button aria-label="Apply">Apply</button></div>
      </body></html>""")
    assert li_applier._classify_apply_page(page) == "external"


def test_apply_on_company_text_classifies_external(page):
    load(page, """
      <html><body><h1>Job</h1>
      <a href="#">Apply on company website</a>
      </body></html>""")
    assert li_applier._classify_apply_page(page) == "external"


def test_clean_page_classifies_none(page):
    """No apply control at all -> the genuine no-button case (throttle /
    closed posting) keeps its meaning."""
    load(page, "<html><body><h1>Job gone</h1></body></html>")
    assert li_applier._classify_apply_page(page) is None


def test_easy_apply_button_is_not_external(page):
    load(page, """
      <html><body>
      <button aria-label="Easy Apply">Easy Apply</button>
      </body></html>""")
    # _classify is only consulted when the EA lookup failed, but it must
    # not flag an EA button as external if it ever sees one
    assert li_applier._classify_apply_page(page) != "external"
    btn = li_applier._apply_button(page)
    assert btn is not None          # the EA path finds it first


# ---------------------------------------------------- upsell dismissal

def test_dismiss_upsell_modal(page):
    load(page, """
      <html><body>
      <h1>Job</h1>
      <div role="dialog" aria-label="This is a modal window">
        <p>Reactivate Premium to see how you fit</p>
        <button aria-label="Dismiss"
                onclick="this.closest('[role=dialog]').style.display='none'">
          Dismiss</button>
      </div>
      <button aria-label="Easy Apply">Easy Apply</button>
      </body></html>""")
    assert li_applier._dismiss_upsell(page) is True
    # modal closed, real content clickable
    assert page.locator("div[role='dialog']").first.is_visible() is False


def test_dismiss_leaves_real_dialogs_alone(page):
    load(page, """
      <html><body>
      <div role="dialog" aria-label="Easy Apply form">
        <p>How many years of experience?</p>
      </div>
      </body></html>""")
    assert li_applier._dismiss_upsell(page) is False
    assert page.locator("div[role='dialog']").first.is_visible() is True


# ---------------------------------------------------- truthful labels

CARD = """
<div class="base-card job-search-card">
  <span>_URN_</span>
  <h3 class="base-search-card__title">Systems Administrator</h3>
  <h4 class="base-search-card__subtitle">Acme</h4>
</div>
"""


def _frag(with_easy_apply: bool) -> str:
    card = CARD.replace("_URN_", "urn:li:jobPosting:1234567890")
    if with_easy_apply:
        card += '<span class="job-search-card__easy-apply-label">' \
                'Easy Apply</span>'
    return card


def test_parse_cards_does_not_force_easy_apply():
    """easy_apply_only=True must not LABEL every card Easy Apply: the
    label comes from the card markup only (externals were entering the
    queue disguised and dying as fake no-apply-button skips)."""
    cards = parse_cards(_frag(False), easy_only=True)
    assert cards and cards[0]["easy_apply"] is False
    cards = parse_cards(_frag(True), easy_only=False)
    assert cards and cards[0]["easy_apply"] is True
