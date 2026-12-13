"""LinkedIn Easy Apply from the job page to a submitted application, on
a scripted copy of the form.

The markup follows the saved real forms (tests/fixtures/li_form_*.html):
a question in a paragraph before its radio group, each option a radio
with its label beside it, form elements tagged data-test-form-element,
a footer with one advance button per step and the submit anchor. The
script keeps to the site's rules: Continue is refused while a required
answer is missing, Submit sends one POST, the confirmation offers Done.
Nothing leaves the test: every request is answered or blocked by the
test, the database, the kill switch, the logs and the screenshots are
temporary files, and the answers are made up.
"""
import html
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import Page, sync_playwright   # noqa: E402

from core import resolver, resume_variants, storage   # noqa: E402
from core import safety as core_safety   # noqa: E402
from core.form_engine import NeedsAnswers, SkipJob   # noqa: E402
from li import applier, secrets as li_secrets, safety   # noqa: E402
from li import triage as li_triage   # noqa: E402

JOB_VIEW = "https://www.linkedin.com/jobs/view/"
RESUME = ("IT Support Specialist, Acme Corp. Windows, Active Directory, "
          "customer service.")
LETTER = ("I support Windows desktops every day and would like to bring "
          "that to your team.")
BANK = [
    ("will you be able to reliably commute to arlington for this job?",
     "Yes"),
    ("what is your earliest start date?", "01/05/2027"),
    ("i agree to the terms and conditions", "I Accept"),
    ("which shift are you available to work?", "Day; Weekend"),
    ("why are you interested in this role?", LETTER),
]
CFG = {
    "profile": {"first_name": "Test", "last_name": "User",
                "phone": "5550100", "city": "Arlington"},
    "facts": {"driver_license": True, "highest_degree": "Associate's Degree"},
    "scoring": {"skills": ["Windows", "Active Directory"]},
    "tracks": {},
    "safety": {"first_run_dry_run": False, "daily_cap": 25},
    "cover_letter": {"enabled": False, "answer_why": False},
}

PAGE_JS = """
(() => {
  const modal = document.getElementById('qa-modal');
  const steps = [...modal.querySelectorAll('[data-qa-step]')];
  let at = 0;
  const shown = el => !!(el.offsetWidth || el.offsetHeight
                         || el.getClientRects().length);
  const missing = step => {
    const gaps = [], seen = new Set();
    for (const el of step.querySelectorAll('input, select, textarea')) {
      const need = el.required || el.getAttribute('aria-required') === 'true'
        || el.hasAttribute('data-qa-required');
      if (el.type === 'radio') {
        if (!need || seen.has(el.name)) continue;
        seen.add(el.name);
        if (![...step.querySelectorAll('input[name="' + el.name + '"]')]
            .some(r => r.checked)) gaps.push(el);
      } else if (el.type === 'checkbox') {
        if (need && !el.checked) gaps.push(el);
      } else if (need && !(el.value || '').trim()) gaps.push(el);
    }
    return gaps;
  };
  const refuse = gaps => {
    for (const el of gaps) {
      const block = el.closest('[data-test-form-element]') || el.parentElement;
      if (block.querySelector('.artdeco-inline-feedback__message')) continue;
      const m = document.createElement('p');
      m.className = 'artdeco-inline-feedback__message';
      m.textContent = 'Please enter a valid answer';
      block.appendChild(m);
    }
  };
  const show = n => {
    at = n;
    steps.forEach((s, k) => { s.style.display = k === n ? '' : 'none'; });
  };
  const collect = () => {
    const out = { follow: document.getElementById('follow-company-checkbox').checked };
    for (const b of modal.querySelectorAll('[data-qa]')) {
      const key = b.dataset.qa;
      const r = b.querySelector('input[type=radio]');
      if (r) { const c = b.querySelector('input[type=radio]:checked'); out[key] = c ? c.value : null; continue; }
      const boxes = [...b.querySelectorAll('input[type=checkbox]')];
      if (boxes.length > 1) { out[key] = boxes.filter(c => c.checked).map(c => c.value); continue; }
      const s = b.querySelector('select');
      if (s) { out[key] = s.selectedIndex >= 0 ? s.options[s.selectedIndex].textContent : ''; continue; }
      if (boxes.length === 1) { out[key] = boxes[0].checked; continue; }
      const t = b.matches('input, textarea') ? b : b.querySelector('input, textarea');
      out[key] = t ? t.value : null;
    }
    return out;
  };
  document.getElementById('qa-apply').addEventListener('click', () => {
    modal.style.display = '';
    show(0);
  });
  modal.addEventListener('click', e => {
    const b = e.target.closest('button');
    if (!b) return;
    if (b.hasAttribute('data-test-modal-close-btn')) {
      document.getElementById('qa-confirm').style.display = '';
      return;
    }
    if (b.hasAttribute('data-control-name')) {     // Discard / keep editing
      document.getElementById('qa-confirm').style.display = 'none';
      modal.style.display = 'none';
      return;
    }
    const submitting = b.hasAttribute('data-live-test-easy-apply-submit-button');
    if (submitting || b.closest('footer')) {
      const gaps = missing(steps[at]);
      if (gaps.length && !window.qaNoChecks) { refuse(gaps); return; }
      if (!submitting) { show(at + 1); return; }
    } else {
      return;
    }
    fetch('/apply/submit', {method: 'POST', body: JSON.stringify(collect())})
      .then(r => r.json())
      .then(j => {
        if (j.ok && window.qaMute) return;
        if (!j.ok) {
          const first = steps[at].querySelector('input, select, textarea');
          refuse([first]);
          return;
        }
        modal.style.display = 'none';
        const done = document.getElementById('qa-done');
        done.style.display = '';
        done.querySelector('button').addEventListener('click', () => {
          done.style.display = 'none';
        });
      });
  });
})();
"""


# ------------------------------------------------------------- the pages

def radio(key, question, options, *, required=True):
    """A question before its group, each option a radio with its label
    beside it -- the shape of the saved real forms."""
    rows = "".join(
        f'<div class="opt"><div class="ctl"><input type="radio" id="{key}{i}"'
        f' name="{key}" value="{html.escape(o)}"'
        f' aria-label="{html.escape(chr(8226) + " " + question)}"'
        f"{' aria-required=\'true\'' if required and i == 0 else ''}>"
        f'<label for="{key}{i}"></label></div>'
        f'<div class="txt"><p>{html.escape(o)}</p></div></div>'
        for i, o in enumerate(options))
    star = "*" if required else ""
    return (f'<div data-test-form-element data-qa="{key}">'
            f'<p>{html.escape(question)} {star}</p>'
            f'<fieldset role="radiogroup">{rows}</fieldset></div>')


def select(key, question, options, *, required=True):
    opts = "".join(f"<option>{html.escape(o)}</option>" for o in options)
    need = ' aria-required="true"' if required else ""
    return (f'<div data-test-form-element data-qa="{key}">'
            f'<label for="{key}">{html.escape(question)} {"*" if required else ""}</label>'
            f"<select id=\"{key}\"{need}><option value=\"\">Select an option</option>"
            f"{opts}</select></div>")


def field(key, question, kind="text", *, required=True):
    need = ' aria-required="true"' if required else ""
    control = (f"<textarea id=\"{key}\"{need}></textarea>" if kind == "textarea"
               else f"<input id=\"{key}\" type=\"{kind}\"{need}>")
    return (f'<div data-test-form-element data-qa="{key}">'
            f'<label for="{key}">{html.escape(question)} {"*" if required else ""}</label>'
            f"{control}</div>")


def checkboxes(key, question, options):
    rows = "".join(
        f'<label class="box"><input type="checkbox" name="{key}" '
        f'value="{html.escape(o)}">{html.escape(o)}</label>' for o in options)
    return (f'<div data-test-form-element data-qa="{key}">'
            f"<fieldset><legend>{html.escape(question)} *</legend>{rows}"
            "</fieldset></div>")


def checkbox(key, statement):
    return (f'<div data-test-form-element data-qa="{key}">'
            f'<label class="box"><input type="checkbox" aria-required="true">'
            f"{html.escape(statement)}</label></div>")


def step(*blocks, footer):
    return (f'<div data-qa-step style="display:none"><p class="qa-count">'
            f"{footer}</p>" + "".join(blocks)
            + f'<footer><button aria-label="{footer}">{footer}</button></footer>'
            "</div>")


CONTACT = (
    '<div data-test-form-element>'
    '<label for="first">First name</label><input id="first" type="text" data-qa="first" value="Test">'
    '<label for="last">Last name</label><input id="last" type="text" data-qa="last" value="User">'
    '<label for="phoneNumber">Phone number</label><input id="phoneNumber" data-qa="phone" aria-required="true">'
    '<label for="homeCity">City</label><input id="homeCity" data-qa="city"></div>')
RESUME_PICK = radio("resume", "Resume", ["Use my standard resume (resume.pdf)",
                                         "resume-old-2019.pdf"], required=False)
QUESTIONS = [
    radio("commute", "Will you be able to reliably commute to Arlington for "
          "this job?", ["Yes", "No"]),
    radio("license", "Do you have a valid driver's license?", ["Yes", "No"]),
    select("edu", "What is your highest level of education?",
           ["High school", "Associate's Degree", "Bachelor's Degree"]),
    field("start", "What is your earliest start date?", "date"),
    field("letter", "Why are you interested in this role?", "textarea"),
    checkboxes("shift", "Which shift are you available to work?",
               ["Day", "Evening", "Night", "Weekend"]),
    checkbox("terms", "I agree to the terms and conditions"),
    radio("gender", "What is your gender?",
          ["Male", "Female", "Decline to self-identify"]),
    select("race", "Which race do you identify with?",
           ["American Indian or Alaska Native", "Asian",
            "Decline to self-identify"]),
]
REVIEW = ('<div data-test-form-element>'
          '<label class="box"><input type="checkbox" id="follow-company-checkbox" checked>'
          'Follow Globex to stay up to date with their jobs.</label>'
          '<button data-live-test-easy-apply-submit-button aria-label="Submit application">'
          'Submit application</button></div>')
STEPS = [
    step(CONTACT, RESUME_PICK, footer="Continue to next step"),
    step(*QUESTIONS, footer="Review your application"),
    step(REVIEW, footer="Submit application"),
]
PAYLOAD = {
    "first": "Test", "last": "User", "phone": "5550100", "city": "Arlington",
    "resume": "Use my standard resume (resume.pdf)", "commute": "Yes",
    "license": "Yes", "edu": "Associate's Degree", "start": "2027-01-05",
    "letter": LETTER, "shift": ["Day", "Weekend"], "terms": True,
    "gender": "Decline to self-identify", "race": "Decline to self-identify",
    "follow": False,
}


def modal(steps):
    return ('<div class="jobs-easy-apply-modal" id="qa-modal" style="display:none">'
            '<div class="jobs-easy-apply-content"><div class="jobs-easy-apply-form">'
            '<button data-test-modal-close-btn aria-label="Dismiss">X</button>'
            + "".join(steps) +
            '<div id="qa-confirm" style="display:none">'
            '<button data-control-name="discard_application_confirm_btn">Discard</button>'
            "</div></div></div></div>")


def job_page(*, apply="easy", steps=STEPS, extra="", flags=""):
    """A job page with the states the applier meets on the way in."""
    if apply == "easy":
        button = ('<button id="qa-apply" aria-label="Easy Apply to IT Support '
                  'Technician at Globex">Easy Apply</button>')
    elif apply == "external":
        button = "<button>Apply</button><p>Apply on company site</p>"
    else:
        button = ""
    page = ("<html><body><h1>IT Support Technician</h1>" + button + extra
            + modal(steps)
            + '<div id="qa-done" style="display:none"><h2>Application submitted'
              '</h2><button>Done</button></div>'
            "<style>.opt{display:flex;align-items:center;gap:8px;margin:4px 0}"
            ".ctl label{display:inline-block;width:18px;height:18px;"
            "border:1px solid #777}"
            ".jobs-easy-apply-modal{position:fixed;inset:40px;background:#fff;"
            "border:1px solid #333;z-index:5;overflow:auto;padding:12px}"
            ".qa-upsell{position:fixed;inset:0;background:rgba(0,0,0,.4);"
            "z-index:9;padding:80px}"
            "</style>" + f"<script>{flags}\n{PAGE_JS}</script></body></html>")
    return page


class Clock:
    """time.time() as the applier sees it: each call a second later, so
    its 6- and 8-second polls end in a blink."""

    def __init__(self):
        self.calls = 0

    def time(self):
        self.calls += 1
        return time.time() + self.calls

    def __getattr__(self, name):
        return getattr(time, name)


class Fake:
    """The site, as far as the test is concerned."""

    def __init__(self, pages, *, ok=True):
        self.pages, self.ok, self.posted = pages, ok, []

    def __call__(self, route, request):
        url = request.url
        if url.endswith("/apply/submit"):
            self.posted.append(json.loads(request.post_data or "null"))
            body = {"ok": self.ok, **({} if self.ok
                                      else {"error": "Please enter a valid answer"})}
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps(body))
        elif "/jobs/view/" in url:
            job_id = url.rstrip("/").split("/")[-1]
            page = self.pages.get(job_id) or job_page()
            route.fulfill(status=200, content_type="text/html", body=page)
        else:
            route.abort()


def job(job_id, **kw):
    return dict({"job_id": job_id, "title": "IT Support Technician",
                 "company": "Globex", "location": "Arlington, VA"}, **kw)


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        yield b
        b.close()


@pytest.fixture
def env(browser, tmp_path, monkeypatch):
    """A page on a fake site, a temporary database, and every file the
    applier writes inside tmp_path."""
    context = browser.new_context()
    page = context.new_page()

    def start(fake):
        context.route("**/*", fake)
        return fake

    conn = storage.create_connection(tmp_path / "jobs.db")
    storage.upsert_jobs(conn, [job(f"qa{i}", score=10 - i)
                               for i in range(1, 9)])
    conn.execute("UPDATE jobs SET status='queued'")
    conn.commit()
    monkeypatch.setattr(applier, "DATA", tmp_path)
    monkeypatch.setattr(applier, "FAILURES_LOG", tmp_path / "failures.log")
    monkeypatch.setattr(applier, "time", Clock())
    monkeypatch.setattr(applier, "random",
                        SimpleNamespace(uniform=lambda a, b: 0.01))
    monkeypatch.setattr(applier, "load_answers", lambda: list(BANK))
    monkeypatch.setattr(safety, "STOP_FILE", tmp_path / "STOP")
    monkeypatch.setattr(safety, "SUBMIT_GATE", tmp_path / "submit.lock")
    monkeypatch.setattr(safety, "ANSWERS_LOG", tmp_path / "needed.log")
    monkeypatch.setattr(safety, "micro", lambda: None)
    monkeypatch.setattr(safety, "sleep_random", lambda *a, **k: None)
    monkeypatch.setattr(safety, "inter_apply_delay", lambda cfg: None)
    monkeypatch.setattr(core_safety, "random",
                        SimpleNamespace(uniform=lambda a, b: 0.0))
    monkeypatch.setattr(li_secrets, "load_secrets",
                        lambda: {"email": "qa@example.com"})
    monkeypatch.setattr(resume_variants, "resolve_resume_path",
                        lambda j, c: Path("qa.pdf"))
    monkeypatch.setattr(li_triage, "_parse_resume", lambda path: RESUME)
    wait = Page.wait_for_timeout
    monkeypatch.setattr(Page, "wait_for_timeout",
                        lambda self, ms: wait(self, min(ms, 40)))
    # only the answers this test hands over: none from the real files
    monkeypatch.setattr(resolver, "_other_bank", lambda module: [])
    yield SimpleNamespace(page=page, conn=conn, tmp=tmp_path, site=start,
                          status=lambda jid: conn.execute(
                              "SELECT status, error FROM jobs WHERE job_id=?",
                              (jid,)).fetchone())
    conn.close()
    context.close()


def apply(env, dry_run, job_id="qa1"):
    # the worker claims a job before it applies to it
    with env.conn:
        env.conn.execute("UPDATE jobs SET status='applying' WHERE job_id=?",
                         (job_id,))
    return applier.apply_job(env.page, CFG, job(job_id), list(BANK),
                             dry_run, conn=env.conn)


# ------------------------------------------------------------ the happy path

def test_dry_run_fills_every_step_and_stops_before_submit(env):
    fake = env.site(Fake({}))
    assert apply(env, dry_run=True) == "dry_run"
    assert fake.posted == []                       # nothing was sent
    assert (env.tmp / "dry_run_qa1.png").exists()
    assert not env.page.locator("#qa-modal").is_visible()   # form discarded


def test_live_run_fills_every_step_and_submits_once(env):
    fake = env.site(Fake({}))
    assert apply(env, dry_run=False) == "submitted"
    assert fake.posted == [PAYLOAD]
    # the confirmation was shown and its Done button closed it again
    assert not env.page.locator("#qa-modal").is_visible()


def test_the_resume_on_file_is_chosen_by_its_marker(env):
    steps = [step(CONTACT, RESUME_PICK, footer="Continue to next step")] \
        + STEPS[1:]
    fake = env.site(Fake({"qa1": job_page(steps=steps)}))
    assert apply(env, dry_run=False) == "submitted"
    assert fake.posted[0]["resume"] == "Use my standard resume (resume.pdf)"


def test_two_pages_in_a_row_of_yes_no_questions_are_two_pages(env):
    """Every page of yes/no questions used to read ('Next', ('Yes', 'No',
    ...)): the page after one was taken for the same page."""
    asked = (
        "Are you willing to undergo a background check, in accordance "
        "with local law/regulations?",
        "Are you comfortable commuting to this job's location?",
        "Are you comfortable working in an onsite setting?",
        "Do you have a valid driver's license?",
        "Are you willing to work overtime?",
        "Do you have a reliable means of transportation?",
    )
    yes_no = [radio(f"q{i}", q, ["Yes", "No"]) for i, q in enumerate(asked, 1)]
    bank = list(BANK) + [(q.lower(), "Yes") for q in asked]
    steps = [STEPS[0],
             step(yes_no[0], yes_no[1], footer="Review your application"),
             step(yes_no[2], yes_no[3], footer="Review your application"),
             step(yes_no[4], yes_no[5], footer="Review your application"),
             STEPS[2]]
    fake = env.site(Fake({"qa1": job_page(steps=steps)}))
    with env.conn:
        env.conn.execute("UPDATE jobs SET status='applying' WHERE job_id='qa1'")
    assert applier.apply_job(env.page, CFG, job("qa1"), bank, False,
                             conn=env.conn) == "submitted"
    assert [fake.posted[0][f"q{i}"] for i in range(1, 7)] == ["Yes"] * 6


def test_an_upsell_dialog_on_top_of_the_page_is_closed_first(env):
    upsell = ('<div class="qa-upsell" role="dialog" aria-label="Premium">'
              '<p>This is a modal window. Try LinkedIn Premium.</p>'
              '<button aria-label="Dismiss">Dismiss</button></div>')
    page = job_page(extra=upsell).replace(
        "</body>", "<script>document.querySelector('.qa-upsell button')"
        ".addEventListener('click', () => "
        "document.querySelector('.qa-upsell').remove());</script></body>")
    fake = env.site(Fake({"qa1": page}))
    assert apply(env, dry_run=False) == "submitted"
    assert fake.posted == [PAYLOAD]


# ------------------------------------------------ what must never be sent

def test_a_question_nobody_can_answer_parks_before_submit(env):
    steps = [STEPS[0], step(QUESTIONS[0], field("maiden", "What is your "
                                                "mother's maiden name?"),
                            footer="Review your application"), STEPS[2]]
    fake = env.site(Fake({"qa1": job_page(steps=steps)}))
    with pytest.raises(NeedsAnswers) as caught:
        apply(env, dry_run=False)
    assert "mother's maiden name" in str(caught.value)
    assert fake.posted == []
    # the whole form is kept for the user to answer later
    assert (env.tmp / "qa" / "parked_qa1.html").exists()
    assert not env.page.locator("#qa-modal").is_visible()


def test_a_demographic_question_is_declined(env):
    # PAYLOAD already shows the decline picks; a form that offers no way
    # to decline is the user's to answer, never a guess
    steps = [STEPS[0], step(QUESTIONS[0],
                            radio("gender", "What is your gender?",
                                  ["Male", "Female"]),
                            footer="Review your application"), STEPS[2]]
    env.site(Fake({"qa1": job_page(steps=steps)}))
    with pytest.raises(NeedsAnswers) as caught:
        apply(env, dry_run=False)
    assert "no decline option" in str(caught.value)


def test_a_step_the_site_refuses_to_leave_is_reported_with_its_message(env):
    """A dropdown that offers nothing but its placeholder: the applier
    leaves it and the site says so."""
    blank = ('<div data-test-form-element data-qa="blank">'
             '<label for="blank">Which site? *</label>'
             '<select id="blank" aria-required="true"><option value="">'
             'Select an option</option></select></div>')
    steps = [STEPS[0], step(blank, footer="Review your application"),
             STEPS[2]]
    fake = env.site(Fake({"qa1": job_page(steps=steps)}))
    with pytest.raises(SkipJob) as caught:
        apply(env, dry_run=False)
    assert "not advancing" in str(caught.value)
    assert "valid answer" in str(caught.value)
    assert fake.posted == []


def test_a_rejected_submit_is_uncertain_and_never_retried(env):
    fake = env.site(Fake({}, ok=False))
    with pytest.raises(storage.SubmissionUncertain):
        apply(env, dry_run=False)
    assert len(fake.posted) == 1
    assert env.status("qa1")[0] == "submitting"    # intent on record


def test_no_confirmation_is_uncertain(env):
    page = job_page(flags="window.qaMute = true;")
    fake = env.site(Fake({"qa1": page}))
    with pytest.raises(storage.SubmissionUncertain) as caught:
        apply(env, dry_run=False)
    assert "No platform confirmation" in str(caught.value)
    assert len(fake.posted) == 1


def test_the_kill_switch_stops_a_submission_that_was_under_way(env):
    stop = env.tmp / "STOP"
    fake = Fake({})

    def arming(route, request):
        if "/jobs/view/" in request.url and not stop.exists():
            stop.write_text("stop", encoding="utf-8")   # armed mid-form
        fake(route, request)

    env.site(arming)
    with pytest.raises(SystemExit):
        apply(env, dry_run=False)
    assert fake.posted == []
    storage.release_claim(env.conn, "qa1")
    assert env.status("qa1")[0] == "queued"           # nothing was sent


def form_that_closes_itself():
    """A page whose form vanishes after the second step, the way one real
    posting's did seven runs running."""
    return job_page(flags="window.qaClose = true;").replace(
        "if (!submitting) { show(at + 1); return; }",
        "if (!submitting) { if (window.qaClose && at === 1) { modal.remove(); return; }"
        " show(at + 1); return; }")


def form_that_redraws_itself():
    """A page whose form drops out of sight for a moment between steps
    while it is being redrawn, then comes back on the next step."""
    return job_page(flags="window.qaSlow = true;").replace(
        "if (!submitting) { show(at + 1); return; }",
        "if (!submitting) { if (window.qaSlow && at === 1) {"
        " modal.style.display = 'none';"
        " setTimeout(() => { modal.style.display = ''; show(at + 1); }, 1500);"
        " return; } show(at + 1); return; }")


def test_a_submission_the_user_never_saw_through_is_never_blind(env):
    """The form closes by itself before Submit: not a failure, not a
    success -- a job for review, with what the page showed kept."""
    fake = env.site(Fake({"qa1": form_that_closes_itself()}))
    with pytest.raises(storage.SubmissionUncertain) as caught:
        apply(env, dry_run=False)
    assert "Form closed" in str(caught.value)
    assert fake.posted == []
    assert (env.tmp / "qa" / "uncertain_qa1.png").exists()
    assert (env.tmp / "qa" / "uncertain_qa1.html").exists()


def test_a_form_that_is_only_being_redrawn_is_not_called_closed(env):
    fake = env.site(Fake({"qa1": form_that_redraws_itself()}))
    assert apply(env, dry_run=False) == "submitted"
    assert fake.posted == [PAYLOAD]
    assert not (env.tmp / "qa" / "uncertain_qa1.png").exists()


def test_a_form_that_closes_before_submit_is_held_for_review(env):
    """Back in the queue it would be first in line again, and would stop
    the next run the same way."""
    fake = env.site(Fake({"qa1": form_that_closes_itself()}))
    out = applier.run(env.conn, env.page, CFG, dry_run=False, run_id="r1")
    assert fake.posted == [] and out["uncertain"] == 1
    status, error = env.status("qa1")
    assert status == "uncertain" and "Form closed" in error
    assert storage.count_jobs(env.conn, "queued") == 7      # not in line
    assert storage.has_event(env.conn, "apply_run_stopped")


# ------------------------------------------------- postings that need a human

@pytest.mark.parametrize("kind,result", [
    ("external", "external"),
    ("none", "no_apply_button"),
])
def test_postings_without_easy_apply_are_sorted_not_attempted(env, kind, result):
    fake = env.site(Fake({"qa1": job_page(apply=kind)}))
    assert apply(env, dry_run=False) == result
    assert fake.posted == []


def test_a_closed_posting_is_skipped(env):
    page = job_page().replace("<h1>IT Support Technician</h1>",
                              "<h1>This job is no longer accepting applications</h1>")
    fake = env.site(Fake({"qa1": page}))
    assert apply(env, dry_run=False) == "closed"
    assert fake.posted == []


def test_a_posting_already_applied_to_is_recorded_not_repeated(env):
    page = job_page(extra='<a class="jobs-s-apply__application-link">Applied</a>')
    fake = env.site(Fake({"qa1": page}))
    assert apply(env, dry_run=False) == "already_applied"
    assert fake.posted == []


# ---------------------------------------------------------- the run loop

def test_a_run_books_each_outcome_rightly(env):
    unknown = step(QUESTIONS[0],
                   field("maiden", "What is your mother's maiden name?"),
                   footer="Review your application")
    pages = {
        "qa2": job_page(steps=[STEPS[0], unknown, STEPS[2]]),
        "qa3": job_page(apply="external"),
        "qa4": job_page().replace("<h1>IT Support Technician</h1>",
                                  "<h1>No longer accepting applications</h1>"),
        "qa5": job_page(extra='<a class="jobs-s-apply__application-link">Applied</a>'),
        "qa6": job_page(apply="none"),
    }
    fake = env.site(Fake(pages))
    with env.conn:                    # only these six are queued
        env.conn.execute("UPDATE jobs SET status='discovered' "
                         "WHERE job_id IN ('qa7','qa8')")
    out = applier.run(env.conn, env.page, CFG, dry_run=False, run_id="r1")
    assert fake.posted == [PAYLOAD]                     # one application
    assert out["submitted"] == 1 and out["needs_answers"] == 1
    assert out["manual"] == 1 and out["closed"] == 1 and out["already"] == 1
    assert [env.status(f"qa{i}")[0] for i in range(1, 7)] == [
        "applied", "needs_answers", "manual", "skipped", "applied", "skipped"]
    assert all(env.status(f"qa{i}")[0] == "discovered" for i in (7, 8))


def test_the_first_day_never_submits_more_than_five(env):
    fake = env.site(Fake({}))
    with env.conn:                    # only these are queued
        env.conn.execute("UPDATE jobs SET status='discovered' "
                         "WHERE job_id IN ('qa7','qa8')")
    out = applier.run(env.conn, env.page, CFG, dry_run=False, run_id="r1")
    assert out["submitted"] == 5 and len(fake.posted) == 5
    assert storage.count_jobs(env.conn, "applied") == 5


def test_an_uncertain_submission_stops_the_whole_run(env):
    fake = env.site(Fake({}, ok=False))
    out = applier.run(env.conn, env.page, CFG, dry_run=False, run_id="r1")
    assert len(fake.posted) == 1                  # never a second try
    assert out["uncertain"] == 1
    assert env.status("qa1")[0] == "uncertain"
    assert env.status("qa2")[0] == "queued"       # not attempted
    assert storage.has_event(env.conn, "apply_run_stopped")


def test_a_dry_run_leaves_every_job_queued(env):
    fake = env.site(Fake({}))
    out = applier.run(env.conn, env.page, CFG, dry_run=True, run_id="r1")
    assert fake.posted == [] and out["dry_run"] == 8
    assert storage.count_jobs(env.conn, "queued") == 8
    assert storage.count_jobs(env.conn, "applied") == 0


def test_hidden_apply_buttons_stop_the_run_and_give_the_jobs_back(env):
    """Five postings in a row without an Easy Apply button means the
    account is being throttled: stop, and requeue what was skipped."""
    fake = env.site(Fake({}, ok=True))
    for i in range(1, 9):
        fake.pages[f"qa{i}"] = job_page(apply="none")
    out = applier.run(env.conn, env.page, CFG, dry_run=False, run_id="r1")
    assert fake.posted == []
    assert out["attempted"] == 5
    assert storage.count_jobs(env.conn, "queued") == 8   # all given back
    assert storage.has_event(env.conn, "apply_throttle")
