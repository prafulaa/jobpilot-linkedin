"""Stage C: walk the Easy Apply modal and submit applications.

Never-guess policy: any required question that does not fuzzy-match the
answer bank aborts that application (status needs_answers) and is logged to
data/answers_needed.log. The bot never invents answers to authorization,
salary, clearance or similar attestations.

The field-walking engine itself lives in core/form_engine.py; this module
holds LinkedIn's selectors, the modal plumbing, and the apply loop."""
import random
import re
import time
from pathlib import Path

from . import safety, storage
from .answers import load_answers
from .browser import human_click
from .search import APPLY_BUTTONS, JOB_VIEW_URL
from core.storage import (SubmissionUncertain, requeue,
                         record_submission_intent,
                         submission_intent_recorded)
from core.form_engine import (
    Engine,
    FormStyle,
    MAX_STEPS,
    NeedsAnswers,
    SkipJob,
    decline_option,
    first_match,
    forensic,
    input_by_label,
    js_click,
    keep_evidence,
    label_in_list,
    pick_doc_option,
    split_list,
    text,
)

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
FAILURES_LOG = DATA / "failures.log"

MODAL_SELECTORS = [".jobs-easy-apply-modal", ".jobs-easy-apply-content",
                   ".jobs-easy-apply-form"]
FOOTER_LABELS = [
    "Submit application", "Enviar solicitud",   # final step
    "Review your application", "Review", "Revisar",
    "Continue to next step",
    "Next", "Siguiente",
    "Done",
]
# Language-independent anchors that survived the 2026 redesign.
SUBMIT_DATA_TEST = "button[data-live-test-easy-apply-submit-button]"
RADIO_TITLE_SEL = ("span[data-test-form-builder-radio-button-"
                   "form-component__title]")
SUBMIT_OK_MARKERS = ("application submitted", "application has been sent",
                     "your application was sent", "application was sent")


def _find_scope(page):
    """The Easy Apply form scope. LinkedIn has used three shapes: legacy
    modal classes, a role=dialog, a dedicated iframe, and (current UI,
    verified live) an INLINE panel rendered in the page -- detected via its
    footer buttons and scoped to the nearest container with form fields.
    reCAPTCHA frames are ambient on every page and never the form."""
    for sel in MODAL_SELECTORS:
        loc = page.locator(sel)
        if loc.count():
            return loc.first
    try:
        dlg = page.locator("div[role='dialog']")
        if dlg.count():
            return dlg.first
    except Exception:
        pass
    # inline apply panel: footer buttons exist -> scope to their container
    for label in FOOTER_LABELS:
        try:
            btns = page.get_by_role("button", name=label, exact=False)
            if not btns.count():
                continue
            cont = btns.first.locator(
                "xpath=ancestor-or-self::*[.//input or .//select "
                "or .//textarea][1]")
            if cont.count():
                return cont.first
            return page
        except Exception:
            continue
    for f in page.frames:
        if f is page.main_frame:
            continue
        furl = (f.url or "").lower()
        if any(k in furl for k in ("recaptcha", "google.com", "protechts",
                                   "ns1p.net", "merchantpool", "preload")):
            continue
        try:
            if f.locator("input, select, button").count() >= 3:
                return f
        except Exception:
            pass
    return None


STYLE = FormStyle(
    footer_labels=tuple(FOOTER_LABELS),
    # a Spanish-language LinkedIn still SUBMITS on this one
    submit_labels=("Submit application", "Enviar solicitud"),
    submit_anchor=SUBMIT_DATA_TEST,
    submit_anchor_label="Submit application",
    title_selectors=(RADIO_TITLE_SEL,
                     "[data-test-single-line-text-form-component__label]",
                     "legend", "fieldset label", "label", ".artdeco-label"),
    error_selectors=".artdeco-inline-feedback__message",
    combo_selector="input[role='combobox'], input[id*='typeahead' i]",
    combo_dropdown_selector=".basic-typeahead__triggered-overlay, "
                            "[role='listbox'], .typeahead-ghost-items",
    resume_words=(".pdf", ".doc", "resume"),
    skip_contact_ids=True,
    combo_entity_fallback=True,
    text_selector=("input[type='text'], input[type='number'], "
                   "input[type='tel'], input[type='email'], "
                   "input[type='date'], input[type='url'], textarea"),
    # like Handshake: prefer an explicit 'use my standard resume'
    # marker over guessing when the variant filename isn't offered
    prefer_default_doc_marker=True,
)


def _identity_pick(qtext: str, options: list[str]) -> int | None:
    """Mechanical identity fields: pick OUR OWN email/phone from the
    options. Matched against the saved login email / config phone; if our
    value isn't among the options, returns None (never pick someone
    else's)."""
    from . import secrets as secrets_mod
    if re.search(r"\be-?mail\b", qtext, re.I):
        mine = (secrets_mod.load_secrets() or {}).get("email", "").lower()
        if mine:
            for i, o in enumerate(options):
                if mine in o.lower():
                    return i
        return None
    if re.search(r"\b(phone|mobile)\b", qtext, re.I):
        try:
            import yaml
            with open(ROOT / "config.yaml", encoding="utf-8") as f:
                mine = re.sub(r"\D", "", str(
                    (yaml.safe_load(f) or {}).get("profile", {}).get(
                        "phone", "")))
        except Exception:
            mine = ""
        if mine:
            for i, o in enumerate(options):
                if mine[-10:] in re.sub(r"\D", "", o):
                    return i
    return None


def _contact_email() -> str:
    """The account's own login email -- the contact address this LinkedIn
    profile already applies with. Used only when the profile has no
    facts.email; a form's 'Email address' box is never guessed."""
    try:
        from . import secrets as secrets_mod
        return str((secrets_mod.load_secrets() or {}).get("email") or "").strip()
    except Exception:
        return ""


def _resume_text_for(job, cfg) -> str:
    """Text of the resume submitted for THIS job (variant-aware): what
    the grounded inference may treat as experience the user claims."""
    try:
        from core.resume_variants import resolve_resume_path
        from .triage import _parse_resume
        path = resolve_resume_path(job or {}, cfg or {})
        return _parse_resume(path) if path else ""
    except Exception:
        return ""


def _applied_companies(conn) -> list[str]:
    """Employers JobPilot already applied to, for 'have you applied here
    before?' questions."""
    try:
        rows = conn.execute(
            "SELECT DISTINCT company FROM jobs WHERE company IS NOT NULL "
            "AND status IN ('applied', 'uncertain')").fetchall()
        return [r[0] for r in rows if r[0]]
    except Exception:
        return []


def _cover_letter_answer(el, q, cfg, job) -> bool:
    """Cover letters and 'why do you want this job?' boxes get the same
    generated letter Handshake uses (config template + the posting's own
    skills + resume evidence)."""
    if job is None or not cfg:
        return False
    from hs import coverletter
    cl = (cfg.get("cover_letter") or {})   # same switches as Handshake
    try:
        if cl.get("enabled", True) and coverletter.looks_like_cover_letter(q):
            return engine._fill_val(el, coverletter.generate(job, cfg))
        if cl.get("answer_why", True) and coverletter.looks_like_why(q):
            return engine._fill_val(el, coverletter.short_why(job, cfg))
    except Exception as e:
        print(f"    note: cover letter not generated ({str(e)[:60]})")
    return False


engine = Engine(STYLE, _find_scope,
                identity_pick=_identity_pick,
                text_pre_answer=_cover_letter_answer,
                submit_ok_markers=SUBMIT_OK_MARKERS)

# ---- module-level bindings (worker/webapp/tests import these names) ----
_question_text = engine.question_text
_el_text = engine.el_text
_field_label = engine.field_label
_is_required = engine.is_required
_first = first_match
_click_radio = engine.click_radio
_fill_radio_group = engine.fill_radio_group
_fill_select = engine.fill_select
_fill_checkable = engine.fill_checkable
_fill_combo = engine.fill_combo
_fill_text_field = engine.fill_text_field
_fill_block = engine.fill_block
_footer_button = engine.footer_button
_step_signature = engine.step_signature
_collect_errors = engine.collect_errors
_submit_confirmed = engine.submit_confirmed
_input_by_label = input_by_label
_split_list = split_list
_label_in_list = label_in_list
_decline_option = decline_option
_pick_resume_option = pick_doc_option
_js_click = js_click
_text = text
harvest_questions = engine.harvest_questions


def _forensic(job, stage: str, err: str):
    forensic(FAILURES_LOG, job, stage, err)


def _has_recaptcha(page) -> bool:
    for f in page.frames:
        u = (f.url or "").lower()
        if "recaptcha" in u and "bframe" in u:
            try:
                el = f.frame_element()
                box = el.bounding_box() if el else None
                if box and box.get("width", 0) > 10 and box.get("height", 0) > 10:
                    return True
            except AttributeError:
                return True
            except Exception:
                continue
    return False


def _open_modal(page):
    """Click Easy Apply (humanized pointer movement) and wait for the form.
    Returns True (form is up), 'challenge' (LinkedIn is verifying --
    reCAPTCHA present, form blocked), or False (form never appeared)."""
    btn = _apply_button(page)
    if btn is None:
        return False
    try:
        btn.scroll_into_view_if_needed(timeout=4000)
        page.wait_for_timeout(random.uniform(800, 1600))
        human_click(page, btn, settle=random.uniform(0.4, 1.0))
    except Exception:
        return False
    deadline = time.time() + 20
    while time.time() < deadline:
        if _find_scope(page) is not None:
            return True
        page.wait_for_timeout(1000)
    return "challenge" if _has_recaptcha(page) else False


def _apply_button(page):
    """Easy Apply button: named button first (survives class obfuscation),
    legacy id/class selectors as fallback."""
    try:
        b = page.get_by_role("button", name=re.compile(r"easy apply", re.I))
        if b.count():
            return b.first
    except Exception:
        pass
    return first_match(page, APPLY_BUTTONS)


def _already_applied(page) -> bool:
    if page.locator(".jobs-s-apply__application-link").count():
        return True
    try:
        low = (page.locator("body").inner_text(timeout=3000) or "")[:6000].lower()
        if any(m in low for m in ("you applied", "applied on",
                                  *SUBMIT_OK_MARKERS)):
            return True
    except Exception:
        pass
    return False


def _on_screen(loc) -> bool:
    """False for a field the form is hiding right now (another step of
    it): it cannot be filled, and nothing is missing from it."""
    try:
        return loc.is_visible()
    except Exception:
        return True


def _fill_contact(scope, page, cfg):
    # First / last name: some forms don't prefill them (mechanical identity)
    p = cfg.get("profile") or {}
    for pat, idpart, val in (
            (r"first\s*name", "first", p.get("first_name")),
            (r"last\s*name|surname|family\s*name", "last", p.get("last_name"))):
        if not val:
            continue
        el = input_by_label(scope, pat)
        if el is None:
            el = first_match(scope, [f"input[id*='{idpart}' i]",
                                     f"input[name*='{idpart}' i]"])
        if el is not None and _on_screen(el):
            try:
                cur = el.input_value(timeout=1500) or ""
                if not cur.strip():
                    el.fill(str(val), timeout=5000)
            except Exception:
                pass
    # Phone: id/name anchors first, then a label matching 'phone'
    phone = first_match(scope, ["input[id*='phoneNumber']",
                                "input[name='phoneNumber']"])
    if phone is None:
        phone = first_match(scope, ["input[type='tel']"])
    if phone is None:
        phone = input_by_label(scope, r"^\s*phone|mobile")
    if phone is not None and not _on_screen(phone):
        phone = None
    if phone is not None:
        val = (cfg["profile"].get("phone") or "").strip()
        if val:
            try:
                phone.fill(val, timeout=5000)
            except Exception as e:
                raise SkipJob(f"could not fill phone: {str(e)[:80]}")
        elif phone.get_attribute("aria-required") == "true":
            raise NeedsAnswers("profile.phone is not set in config.yaml "
                               "(required by form)")
    # Home city: id anchors, then a label matching 'city'
    city = first_match(scope, ["input[id*='HOME-CITY']", "input[id*='city-HOME']",
                               "input[id*='homeCity' i]"])
    if city is None:
        city = input_by_label(scope, r"home\s*city|^city")
    if city is not None and _on_screen(city):
        val = (cfg["profile"].get("city") or "").strip()
        if val:
            try:
                city.fill(val, timeout=5000)
            except Exception:
                pass  # best effort; validation will flag it if required


def _fill_resume(scope, page, cfg, job=None):
    from core.resume_variants import resolve_resume_path
    file_input = scope.locator("input[type='file']")
    resume = resolve_resume_path(job or {}, cfg)
    if file_input.count():
        if resume.exists():
            try:
                file_input.first.set_input_files(str(resume), timeout=15000)
                page.wait_for_timeout(2500)  # let the upload settle
            except Exception as e:
                raise SkipJob(f"resume upload failed: {str(e)[:80]}")
        else:
            raise NeedsAnswers(f"resume file missing: {resume}")
    else:
        saved = scope.locator(
            "label", has_text=re.compile("saved resume", re.I)).first
        if saved.count():
            try:
                saved.click(timeout=4000)
            except Exception:
                pass



def _discard(page):
    try:
        close = page.locator("button[data-test-modal-close-btn]").first
        if not close.count():
            close = page.locator(".jobs-easy-apply-modal "
                                 "button[aria-label*='Dismiss']").first
        close.click(timeout=5000)
        page.wait_for_timeout(800)
        conf = page.locator(
            "button[data-control-name='discard_application_confirm_btn']").first
        if not conf.count():
            conf = page.locator("button", has_text=re.compile("^discard$", re.I)).first
        if conf.count():
            conf.click(timeout=5000)
            page.wait_for_timeout(800)
    except Exception:
        pass


def _click_done(page):
    """Post-submit confirmation often shows a Done button (researched
    GodsScion behavior); clicking it closes the panel cleanly."""
    try:
        done = page.get_by_role("button", name="Done", exact=True)
        for i in range(min(done.count(), 4)):
            b = done.nth(i)
            if b.is_visible():
                b.click(timeout=3000)
                page.wait_for_timeout(1000)
                return
    except Exception:
        pass


def _uncheck_follow(page):
    for sel in ("#follow-company-checkbox",
                "input[type='checkbox'][id*='follow-company']"):
        cb = page.locator(sel)
        if cb.count():
            try:
                if cb.first.is_checked():
                    cb.first.click(timeout=4000)
            except Exception:
                pass
            return
    # redesigned label text: "Follow <Company> to stay up to date..."
    try:
        lab = page.locator("label", has_text=re.compile(r"^follow\b.+"
                                                        r"(page|company)",
                                                        re.I)).first
        if lab.count():
            fid = lab.get_attribute("for") or ""
            if fid:
                cbx = page.locator(f"input[id='{fid}']")
                if cbx.count() and cbx.first.is_checked():
                    lab.click(timeout=3000)
    except Exception:
        pass


def _classify_apply_page(page) -> str | None:
    """When no Easy Apply button was found: is this an external-ATS
    posting, a lost session, or a genuine no-button case? Externals go
    to the Manual queue instead of faking a throttle signal."""
    url = (page.url or "").lower()
    if "/login" in url or "authwall" in url:
        return "session_lost"
    try:
        body = (page.locator("body").inner_text(timeout=2000)
                or "")[:4000].lower()
    except Exception:
        body = ""
    if "apply on company" in body or "apply on external" in body:
        return "external"
    try:
        anyb = page.get_by_role("button", name=re.compile(r"\bapply\b",
                                                          re.I))
        for i in range(min(anyb.count(), 4)):
            b = anyb.nth(i)
            if not b.is_visible():
                continue
            label = ((b.get_attribute("aria-label") or "")
                     + " " + (b.inner_text(timeout=600) or "")).lower()
            if "easy apply" in label:
                # that IS our button (EA lookup must have drifted) --
                # never mislabel it as an external posting
                continue
            # an Apply control that is not Easy Apply = company site
            return "external"
    except Exception:
        pass
    return None


def _dismiss_upsell(page):
    """LinkedIn sometimes overlays a Premium/upsell modal ('This is a
    modal window') on top of the apply flow, hiding the real form from
    scope/footer detection. Close it and give the page a beat."""
    try:
        dialogs = page.locator("div[role='dialog']")
        for i in range(min(dialogs.count(), 4)):
            dlg = dialogs.nth(i)
            if not dlg.is_visible():
                continue
            txt = (dlg.inner_text(timeout=800) or "").lower()[:400]
            if not any(k in txt for k in ("premium", "reactivate",
                                          "this is a modal window")):
                continue
            for sel in ("button[aria-label='Dismiss']",
                        "button[aria-label='Close']",
                        "button[data-test-modal-close-btn]"):
                b = dlg.locator(sel)
                if b.count() and b.first.is_visible():
                    b.first.click(timeout=2000)
                    page.wait_for_timeout(600)
                    return True
    except Exception:
        pass
    return False

def _wait_submitted(page, timeout_ms: int = 8000) -> bool:
    """Wait for explicit confirmation that the application was submitted."""
    deadline = time.time() + timeout_ms / 1000
    while time.time() < deadline:
        if _submit_confirmed(page) or _already_applied(page):
            return True
        page.wait_for_timeout(250)
    return _submit_confirmed(page) or _already_applied(page)


def _wait_step_change(page, before, timeout_ms: int = 6000) -> bool:
    """Poll for the step signature to change after an advance click
    (fixed 1.8-2.8s sleeps became the floor, not the ceiling)."""
    deadline = time.time() + timeout_ms / 1000
    while time.time() < deadline:
        page.wait_for_timeout(300)
        if _step_signature(page) != before:
            return True
    return _step_signature(page) != before

def _safe_step_click(page):
    """Console-click the footer button ONLY while it is still a
    non-submit button. Footer locators are lazy: when a click actually
    advanced the form but the render beat the signature poll, the old
    chain can resolve to the NEXT step's Submit -- a blind re-click
    would submit outside the submit gate and the daily-cap accounting."""
    try:
        label, fbtn = _footer_button(page)
        if fbtn is not None and label not in engine.style.submit_labels:
            js_click(fbtn)
    except Exception:
        pass

def _check_daily_limit(page):
    for err in _collect_errors(page):
        if "daily application limit" in err.lower():
            raise safety.DailyLimitHit(err)
    toast = text(page.locator(".artdeco-toast-item").first, timeout=1000)
    if "daily application limit" in toast.lower():
        raise safety.DailyLimitHit(toast)


def apply_job(page, cfg, job, answers, dry_run: bool, *, conn=None) -> str:
    """Returns one of: submitted, dry_run, already_applied, closed,
    external, no_apply_button, modal_failed, captcha_blocked."""
    page.goto(JOB_VIEW_URL.format(job_id=job["job_id"]),
              wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(random.uniform(900, 1700))
    _dismiss_upsell(page)

    if _already_applied(page):
        return "already_applied"

    # closed postings: fast, correctly-labeled exit
    try:
        head = (page.locator("body").inner_text(timeout=4000)
                or "")[:4000].lower()
        if "no longer accepting applications" in head:
            return "closed"
    except Exception:
        pass

    # The job view is a slow SPA: poll for the apply button for up to 12s
    # instead of a single fast lookup.
    btn, waited = None, 0.0
    while btn is None and waited < 12:
        btn = _apply_button(page)
        if btn is None:
            page.wait_for_timeout(1500)
            waited += 1.5
    if btn is None:
        # slow render: one reload often brings the button up (jobs were
        # being wrongly skipped as no_apply_button)
        try:
            page.reload(wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(random.uniform(1500, 2500))
            waited = 0.0
            while btn is None and waited < 8:
                btn = _apply_button(page)
                if btn is None:
                    page.wait_for_timeout(1500)
                    waited += 1.5
        except Exception:
            pass
    if btn is None:
        _dismiss_upsell(page)
        why = _classify_apply_page(page)
        return why or "no_apply_button"
    label = text(btn, timeout=2000).lower()
    if label and "easy apply" not in label:
        return "external"

    opened = _open_modal(page)
    if opened == "challenge":
        print("     verification on this click -- quick wait for the form...")
        deadline = time.time() + 35
        while time.time() < deadline:
            page.wait_for_timeout(2500)
            if _find_scope(page) is not None:
                opened = True
                break
    if opened is not True:
        if _already_applied(page):
            return "already_applied"
        return "captcha_blocked" if opened == "challenge" else "modal_failed"

    # grounded answers for questions the bank has not seen: profile
    # facts, this job's resume, the other boards' banks, application history
    engine.set_context(cfg, job, _resume_text_for(job, cfg), answers,
                       applied_companies=_applied_companies(conn),
                       contact_email=_contact_email())

    try:
        prev_sig = None
        for _step in range(MAX_STEPS):
            scope = _find_scope(page)
            if scope is None:
                # the form may only be re-rendering between steps: give
                # it a moment before calling it closed
                deadline = time.time() + 6
                while scope is None and time.time() < deadline:
                    page.wait_for_timeout(1000)
                    scope = _find_scope(page)
            if scope is None:
                # form closed mid-loop: either it submitted (modal
                # auto-close) or it vanished unexpectedly -- never record
                # a blind failure; check evidence, else park for
                # reconciliation
                if _already_applied(page):
                    return "already_applied"
                keep_evidence(page, DATA, f"uncertain_{job['job_id']}")
                raise SubmissionUncertain(
                    "Form closed before confirmation -- check the "
                    "platform application history before retrying")
            _fill_contact(scope, page, cfg)
            _fill_resume(scope, page, cfg, job=job)
            blocks = scope.locator("div[data-test-form-element]")
            n = blocks.count()
            # If LinkedIn obliterates data-test-form-element, treat the whole
            # form scope as one block -- _fill_block walks every field anyway.
            block_list = [blocks.nth(i) for i in range(n)] if n else [scope]
            for b in block_list:
                _fill_block(b, page, cfg, answers, job, scope=scope)
            if n:
                # straggler sweep: fields living outside any test-form block
                # (redesigned forms scatter them) -- fills are idempotent.
                _fill_block(scope, page, cfg, answers, job, scope=scope,
                            skip_radios=True)
            page.wait_for_timeout(450)

            label, fbtn = _footer_button(page)
            if fbtn is None:
                errs = _collect_errors(page)
                # capture evidence for selector debugging
                shot = DATA / "qa" / f"fail_{job['job_id']}.png"
                snippet = ""
                try:
                    (DATA / "qa").mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(shot), full_page=False)
                    if hasattr(scope, "inner_text"):
                        raw = scope.inner_text(timeout=2000) or ""
                    else:  # Frame scope
                        raw = scope.locator("body").inner_text(timeout=2000) or ""
                    snippet = " ".join(raw.split())[:120]
                except Exception:
                    pass
                raise SkipJob(f"no footer button; errors: {errs[:2]}; "
                              f"scope: {type(scope).__name__}; "
                              f"text: {snippet or 'n/a'}")

            sig = _step_signature(page)
            if sig == prev_sig and label not in engine.style.submit_labels:
                errs = _collect_errors(page)
                raise SkipJob(f"form not advancing; errors: {errs[:2]}")
            prev_sig = sig

            if label in engine.style.submit_labels:
                if dry_run or cfg.get("safety", {}).get("first_run_dry_run", True):
                    shot = DATA / f"dry_run_{job['job_id']}.png"
                    try:
                        page.screenshot(path=str(shot), full_page=False)
                    except Exception:
                        pass
                    _discard(page)
                    return "dry_run"
                _uncheck_follow(page)
                safety.micro()
                from core.resume_variants import intended_resume_version

                with safety.submit_gate_wait():
                    safety.check_kill_switch()
                    record_submission_intent(conn, job["job_id"], intended_resume_version(job, cfg))
                    try:
                        fbtn.click(timeout=8000)
                        if not _wait_submitted(page):
                            raise SubmissionUncertain("No platform confirmation")
                    except SubmissionUncertain:
                        keep_evidence(page, DATA,
                                      f"uncertain_{job['job_id']}")
                        raise        # keep the reason that was found
                    except Exception as exc:
                        keep_evidence(page, DATA,
                                      f"uncertain_{job['job_id']}")
                        raise SubmissionUncertain(
                            "Check the platform application history before retrying") from exc
                try:
                    _click_done(page)
                except Exception:
                    pass
                return "submitted"
            else:
                sig_before = _step_signature(page)
                try:
                    fbtn.click(timeout=8000)
                except Exception:
                    _safe_step_click(page)
                if not _wait_step_change(page, sig_before):
                    # visual click did not advance the form -- console
                    # click, but never on a Submit button (see helper)
                    _safe_step_click(page)
                    _wait_step_change(page, sig_before)
                _check_daily_limit(page)
        raise SkipJob(f"exceeded {MAX_STEPS} form steps")
    except (NeedsAnswers, SkipJob) as e:
        # keep the full question set for future reference
        try:
            e.harvest = harvest_questions(page)
        except Exception:
            e.harvest = []
        try:
            (DATA / "qa").mkdir(parents=True, exist_ok=True)
            shot = DATA / "qa" / f"parked_{job['job_id']}.html"
            shot.write_text(page.content(), encoding="utf-8")
        except Exception:
            pass
        _discard(page)
        raise
    except safety.DailyLimitHit:
        _discard(page)
        raise


def run(conn, page, cfg, dry_run: bool, max_apps: int | None = None,
        run_id: str | None = None) -> dict:
    import uuid
    from core.storage import (SubmissionUncertain, claim_job,
                             hold_for_review, release_claim)

    dry_run = bool(dry_run or cfg.get("safety", {}).get("first_run_dry_run", True))
    run_id = run_id or uuid.uuid4().hex
    answers = load_answers()
    queued_count = storage.count_jobs(conn, "queued")
    if not queued_count:
        print("  No queued jobs. Run `python main.py search` then `triage` first.")
        return {"attempted": 0}

    cap = safety.effective_cap(cfg, storage.live_days(conn, include_today=False))
    budget = max_apps if max_apps is not None else (15 if dry_run else None)
    if dry_run:
        print(f"  DRY RUN: at most {budget} jobs this pass; {queued_count} queued")

    out = {"attempted": 0, "submitted": 0, "dry_run": 0, "already": 0,
           "needs_answers": 0, "external": 0, "failed": 0, "limit_hit": False}
    consecutive_nab = 0
    consecutive_modal = 0
    consecutive_captcha = 0
    nab_ids = []            # jobs eaten by a throttle streak (requeued)

    while True:
        safety.check_kill_switch()
        job = claim_job(conn, run_id=run_id, max_apps=budget,
                        daily_cap=None if dry_run else cap)
        if job is None:
            break
        title = (job["title"] or "?")[:50]
        print(f"  -> [{out['attempted'] + 1}] {title} @ {job['company']}")
        out["attempted"] += 1
        try:
            result = apply_job(page, cfg, job, answers, dry_run, conn=conn)
            if result != "no_apply_button":
                consecutive_nab = 0
                nab_ids.clear()   # earlier casualties are not this streak's
            if result != "modal_failed":
                consecutive_modal = 0
            if result != "captcha_blocked":
                consecutive_captcha = 0
            if result == "submitted":
                storage.mark(conn, job["job_id"], "applied")
                storage.log_event(conn, "applied", job["job_id"], job["title"] or "")
                out["submitted"] += 1
                print(f"     SUBMITTED ({out['submitted']}/{cap if not dry_run else '?'})")
                if not dry_run:
                    safety.inter_apply_delay(cfg)
                else:
                    safety.sleep_random(5, 12, label="next dry-run job:")
            elif result == "dry_run":
                storage.log_event(conn, "dry_run", job["job_id"], job["title"] or "")
                out["dry_run"] += 1
                print("     dry-run: form filled, submitted nothing "
                      "(screenshot in data/)")
                print(f"     dry-run progress {out['dry_run']}/{budget}")
                safety.sleep_random(5, 12, label="next dry-run job:")
            elif result == "already_applied":
                storage.mark(conn, job["job_id"], "applied",
                             error="already applied before bot run")
                out["already"] += 1
                print("     already applied on LinkedIn -- recorded, skipped")
            elif result == "closed":
                storage.mark(conn, job["job_id"], "skipped",
                             error="no longer accepting applications")
                out["closed"] = out.get("closed", 0) + 1
                _forensic(job, "open", "posting closed")
                print("     posting closed -- recorded and skipped")
            elif result == "external":
                # external ATS: route to the human like triage does for
                # known-external postings -- a terminal skip hides the job
                storage.mark(conn, job["job_id"], "manual",
                             error="external application (company site)")
                out["manual"] = out.get("manual", 0) + 1
                print("     external posting -- moved to the Manual queue")
            elif result == "no_apply_button":
                storage.mark(conn, job["job_id"], "skipped", error=result)
                out["failed"] += 1
                _forensic(job, "open", "no apply button (closed?)")
                # a streak of these means LinkedIn is throttling the
                # account (button hidden) -- stop to protect the queue,
                # and give the streak's transient casualties back
                consecutive_nab += 1
                nab_ids.append(job["job_id"])
                if consecutive_nab >= 5:
                    for jid in nab_ids:
                        requeue(conn, jid,
                                "Easy Apply button hidden (throttled) "
                                "-- requeued")
                    out["failed"] -= len(nab_ids)
                    print("  5 in a row without an Easy Apply button -- "
                          "LinkedIn apply throttle; stopping (jobs stay "
                          "queued).")
                    storage.log_event(conn, "apply_throttle", None,
                                      "Easy Apply button hidden "
                                      "(account throttled)")
                    break
                print("     skipped (no apply button)")
            elif result == "modal_failed":
                out["failed"] += 1
                consecutive_modal += 1
                storage.mark(conn, job["job_id"], "failed",
                             error="apply form did not open (LinkedIn "
                                   "soft-block / bot check)")
                print("     apply form did not open (LinkedIn soft-block)")
                if consecutive_modal >= 3:
                    print("     3 in a row blocked -- stopping this run.")
                    print("     Warm up the profile: browse LinkedIn manually")
                    print("     in this browser (feed, jobs) for a while, or")
                    print("     apply to 1-2 jobs by hand, then retry.")
                    storage.log_event(conn, "soft_block", None,
                                      "3 consecutive form-open failures")
                    break
            elif result == "session_lost":
                out["failed"] += 1
                storage.mark(conn, job["job_id"], "manual",
                             error="session lost (login wall) -- log in, "
                                   "then retry")
                print("     Session lost (login wall) -- stopping this "
                      "run; queue preserved.")
                break
            elif result == "captcha_blocked":
                out["failed"] += 1
                _forensic(job, "open", "captcha wall (reCAPTCHA on click)")
                storage.mark(conn, job["job_id"], "manual",
                             error="captcha wall -- one-click apply needed")
                print("     CAPTCHA wall again -- moved to the Manual queue")
                print("     (Jobs -> Manual: one click each, ~15s per job).")
                storage.log_event(conn, "captcha", job["job_id"],
                                  "Easy Apply blocked by reCAPTCHA")
                # human may still complete it: don't stop the whole run on
                # the first wall; 25 walls means the whole queue is walled
                consecutive_captcha += 1
                if consecutive_captcha >= 25:
                    print("     25 open-failures in a row -- whole queue "
                          "walled; stopping (Easy Apply paused).")
                    break
                safety.sleep_random(4, 8, label="next:")
        except SubmissionUncertain as exc:
            print(f"     Submission needs review: {exc}")
            out["uncertain"] = out.get("uncertain", 0) + 1
            hold_for_review(conn, job["job_id"], str(exc))
            storage.log_event(conn, "apply_run_stopped", detail=run_id)
            break
        except NeedsAnswers as e:
            out["needs_answers"] += 1
            safety.log_needed_answer(job, str(e))
            _forensic(job, "question", str(e))
            for extra in getattr(e, "harvest", []) or []:
                if extra and extra not in str(e):
                    safety.log_needed_answer(job, f"(also on form) {extra}")
            storage.mark(conn, job["job_id"], "needs_answers",
                         error=str(e)[:300])
            storage.log_event(conn, "needs_answers", job["job_id"],
                              str(e)[:120])
            print(f"     needs answer: {str(e)[:90]} (logged; job parked)")
            safety.sleep_random(3, 7, label="breather:")
        except safety.DailyLimitHit as e:
            out["limit_hit"] = True
            storage.log_event(conn, "apply_run_stopped", detail=run_id)
            print(f"     LinkedIn daily limit message: {str(e)[:100]}")
            storage.log_event(conn, "daily_limit", job["job_id"], str(e)[:200])
            break
        except SkipJob as e:
            out["failed"] += 1
            _forensic(job, "form", str(e))
            for extra in getattr(e, "harvest", []) or []:
                safety.log_needed_answer(job, f"(from failed form) {extra}")
            storage.mark(conn, job["job_id"], "failed", error=str(e)[:300])
            print(f"     failed: {str(e)[:100]}")
            safety.sleep_random(6, 12, label="breather:")
        except Exception as e:
            msg = str(e)
            if "has been closed" in msg or "TargetClosed" in msg:
                # the Chrome window was closed by hand -- stop the run
                # cleanly; the current job stays queued, nothing failed
                print("     Browser window was closed -- stopping this run "
                      "(nothing marked failed).")
                break
            if submission_intent_recorded(conn, job["job_id"]):
                # the Submit click already went out: the platform may have
                # ACCEPTED. Review, never 'failed' (the dashboard re-queues
                # failed rows for a second submission) and never a requeue.
                out["uncertain"] = out.get("uncertain", 0) + 1
                storage.mark(conn, job["job_id"], "uncertain",
                             error="Check the platform application history "
                                   "before retrying")
                print("     error after submit intent -- job parked as "
                      "uncertain (needs review)")
                storage.log_event(conn, "apply_run_stopped", detail=run_id)
                break
            out["failed"] += 1
            storage.mark(conn, job["job_id"], "failed",
                         error=f"unexpected: {msg[:200]}")
            print(f"     unexpected error: {msg[:100]}")
            safety.sleep_random(3, 7, label="breather:")

        finally:
            release_claim(conn, job["job_id"])

    if out["submitted"]:
        storage.log_event(conn, "apply_session", None,
                          f"submitted={out['submitted']} dry_run={out['dry_run']}")
    return out
