"""Shared application-form engine.

One implementation of the field-walking/filling logic that used to be
copy-pasted between li/applier.py and hs/applier.py. Each site constructs
an Engine with:

  - a FormStyle (selector strings and label lists that differ per board)
  - its find_scope() (what "the open form" means on that site)
  - optional hooks for genuinely site-specific behaviour (identity
    pickers, document selection, cover-letter generation, ...)

Everything here follows the never-guess policy: a required question with
no banked answer and no grounded inference raises NeedsAnswers; the
caller parks the job and logs it. The engine never invents answers.
Grounded inference (core/resolver.py) only restates what the user has
already put in their answer bank, profile facts, resume or history.
"""
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from . import resolver
from .answers import (agreement_option, best_option, match_question,
                      truthy)
from .classifier import DECLINE, EEO_RE, classify_form_answer

# ---------------------------------------------------------------- style


@dataclass(frozen=True)
class FormStyle:
    """Per-site selector strings and labels."""
    footer_labels: Tuple[str, ...]        # advance/submit labels, EN+ES
    submit_labels: Tuple[str, ...]        # footer labels meaning SUBMIT
    submit_anchor: Optional[str] = None   # language-independent submit
    submit_anchor_label: str = "Submit application"
    title_selectors: Tuple[str, ...] = ()  # question-title chain
    extra_junk: str = ""                  # extra junk-label regex fragment
    error_selectors: str = ".artdeco-inline-feedback__message"
    combo_selector: str = "input[role='combobox'], input[id*='typeahead' i]"
    combo_dropdown_selector: str = "[role='listbox']"
    text_selector: str = ("input[type='text'], input[type='number'], "
                          "input[type='tel'], input[type='email'], "
                          "input[type='date'], textarea")
    resume_words: Tuple[str, ...] = (".pdf", ".doc", "resume")
    skip_contact_ids: bool = True         # skip phone/city ids (contact
                                          # pre-pass already filled them)
    prefer_default_doc_marker: bool = False  # 'use my standard resume'
    combo_entity_fallback: bool = False   # LinkedIn entity-list chips
    combo_handled_within: str = ""        # containers whose boxes the site
                                          # code fills itself (not questions)
    name: str = "LinkedIn"


# EEO (voluntary self-ID) questions use classifier.EEO_RE so the engine
# and the classifier can never disagree about what counts as one.
# explain-style free-text questions (see fill_text_field's bare-yes guard)
EXPLAIN_RE = re.compile(r"\b(explain|describe|why)\b|why_", re.I)
DECLINE_TERMS = ("don't wish", "do not wish", "prefer not", "not wish",
                 "decline", "self-identify", "wish not", "not want to",
                 "do not want")

# Text that is never a question (character counters, helpers, placeholders)
_JUNK_LABEL_BASE = (r"^(?:invalid input\s*)?\d+(?:\s*/\s*\d+)?\s*\d*\s*of\s+"
                    r"\d+\s+characters?"
                    r"|^required$|^select an option$|^optional$"
                    r"|^(?:choose one|select|please select)\s*[.…]*$")

MAX_STEPS = 15


class SkipJob(Exception):
    """This job cannot be applied to automatically; message says why."""


class NeedsAnswers(Exception):
    """A required question is missing from the answer bank."""


# ------------------------------------------------------- shared JS probes

QTEXT_JS = """el => {
  const lg = el.querySelector('legend');
  if (lg && lg.textContent.trim()) return lg.textContent.trim();
  for (const child of el.children) {
    if (!child.querySelector('input[type=radio]')) {
      const t = child.textContent.trim();
      if (t) return t.slice(0, 200);
    }
  }
  // The question may render as a plain element BEFORE the group (2026
  // LinkedIn forms do this). Walk previous siblings, skipping anything
  // that contains options (inputs).
  let sib = el.previousElementSibling;
  for (let i = 0; i < 4 && sib; i++) {
    if (!sib.querySelector('input')) {
      const t = sib.textContent.trim();
      if (t) return t.slice(0, 200);
    }
    sib = sib.previousElementSibling;
  }
  return '';
}"""

LABEL_JS = """el => {
    if (el.id) {
      const l = document.querySelector(`label[for="${el.id}"]`);
      if (l && l.textContent.trim()) return l.textContent.trim();
    }
    let p = el.closest('label');
    if (p && p.textContent.trim()) return p.textContent.trim();
    p = el.parentElement;
    for (let i = 0; i < 3 && p; i++) {
      const t = p.textContent.trim();
      if (t) return t;
      p = p.parentElement;
    }
    return el.getAttribute('aria-label') || '';
}"""

# A <select>'s label without the select's own option texts ("Month" stays
# "Month" instead of "MonthJanuaryFebruaryMarch...").
LABEL_NO_OPTIONS_JS = """el => {
  const clean = node => {
    const c = node.cloneNode(true);
    c.querySelectorAll('select, option, [role=listbox], [role=option]').forEach(n => n.remove());
    return (c.textContent || '').replace(/\\s+/g, ' ').trim();
  };
  let lab = null;
  if (el.id) lab = document.querySelector(`label[for="${el.id}"]`);
  if (!lab) lab = el.closest('label');
  if (lab) { const t = clean(lab); if (t) return t.slice(0, 200); }
  let p = el.parentElement;
  for (let i = 0; i < 3 && p; i++) { const t = clean(p); if (t) return t.slice(0, 200); p = p.parentElement; }
  return el.getAttribute('aria-label') || '';
}"""


# ------------------------------------------------------------- helpers

def text(loc, timeout=2500) -> str:
    try:
        return (loc.inner_text(timeout=timeout) or "").strip()
    except Exception:
        return ""


def first_match(scope, selectors):
    for sel in selectors:
        loc = scope.locator(sel)
        if loc.count():
            return loc.first
    return None


def split_list(answer: str) -> List[str]:
    """Multi-select answers use ';' or ',' separators. Bare 'and' is NOT
    a separator: 'Procter and Gamble' must stay ONE chip -- bank lists
    as 'Python, SQL, Docker'."""
    return [p.strip() for p in re.split(r"[;,]", answer) if p.strip()]


def _normalize_date(value: str) -> Optional[str]:
    """YYYY-MM-DD from common banked formats, else None (park)."""
    v = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        return v
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", v)
    if m:
        try:
            return datetime(int(m.group(3)), int(m.group(1)),
                            int(m.group(2))).strftime("%Y-%m-%d")
        except ValueError:
            return None
    m = re.fullmatch(r"([A-Za-z]+)\.?\s+(\d{1,2}),?\s+(\d{4})", v)
    if m:
        try:
            return datetime.strptime(
                f"{m.group(1)} {m.group(2)} {m.group(3)}",
                "%B %d %Y").strftime("%Y-%m-%d")
        except ValueError:
            return None
    return None


def label_in_list(label: str, answer: str) -> bool:
    from rapidfuzz import fuzz
    l = re.sub(r"[^a-z0-9+#.\s]", " ", label.lower()).strip()
    for item in split_list(answer):
        if max(fuzz.token_set_ratio(l, item), fuzz.ratio(l, item.lower())) >= 80:
            return True
    return False


def decline_option(options: List[str]) -> Optional[int]:
    """Index of the decline/self-identify-later option in EEO questions."""
    for i, o in enumerate(options):
        low = o.lower()
        if any(k in low for k in DECLINE_TERMS):
            return i
    return None


def pick_doc_option(options_clean: List[str], cfg: dict,
                    prefer_default_marker: bool = False,
                    job: dict = None) -> Optional[int]:
    """Resume/document-selector group: prefer the option matching the
    (variant-aware) resume's filename, else (optionally) an explicit 'use
    my standard resume' marker, else the newest by embedded date, else
    None (park -- silently attaching document #0 can submit the wrong
    resume). Mechanical choice, not an attestation."""
    want = ""
    try:
        if job is not None:
            from .resume_variants import resolve_resume_path
            want = resolve_resume_path(job, cfg).stem.lower()
        else:
            want = Path(cfg["profile"].get("resume_path", "")).stem.lower()
    except Exception:
        pass
    want_sq = re.sub(r"[^a-z0-9]", "", want)
    if want_sq:
        # exact filename match first: a substring 'resume' would happily
        # grab 'MyResumeBackup2023' when several docs share the stem
        for i, o in enumerate(options_clean):
            if re.sub(r"[^a-z0-9]", "", o.lower()) == want_sq:
                return i
        for i, o in enumerate(options_clean):
            if want_sq in re.sub(r"[^a-z0-9]", "", o.lower()):
                return i
    if prefer_default_marker:
        for i, o in enumerate(options_clean):
            if re.search(r"\bdefault\b|use my\b|standard\b", o.lower()):
                return i
    best, best_date = None, None
    for i, o in enumerate(options_clean):
        m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", o)
        if m:
            try:
                d = datetime(int(m.group(3)), int(m.group(1)),
                             int(m.group(2)))
                if best_date is None or d > best_date:
                    best, best_date = i, d
            except ValueError:
                pass
    # no match anywhere: return None (park) -- silently attaching
    # document #0 can submit the wrong resume
    return best


def input_by_label(scope, pattern):
    """Visible input whose label text matches a regex (ids may be
    obfuscated, so label text is the anchor)."""
    try:
        labs = scope.locator("label", has_text=re.compile(pattern, re.I))
        for i in range(min(labs.count(), 6)):
            fid = labs.nth(i).get_attribute("for") or ""
            if not fid:
                continue
            inp = scope.locator(f"input[id='{fid}']")
            if inp.count() and inp.first.is_visible():
                return inp.first
    except Exception:
        pass
    return None


def js_click(loc):
    """Console-level click: dispatch the element's own click handler via
    page JS. Immune to overlay interception that eats Playwright clicks."""
    loc.evaluate("el => el.click()")


def forensic(log_path: Path, job, stage: str, err: str):
    """Append a structured failure record to the site's failures.log."""
    from . import storage
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(f"{storage.utcnow()} | {job['job_id']} | "
                    f"{(job['title'] or '?')[:44]} | stage={stage} | "
                    f"{str(err)[:220]}\n")
    except Exception:
        pass


def keep_evidence(page, data_dir: Path, stem: str) -> None:
    """What the platform showed when a submission ended unclear: a
    screenshot and the page itself, beside the other qa files (and
    pruned with them)."""
    try:
        out = Path(data_dir) / "qa"
        out.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(out / f"{stem}.png"), full_page=False)
        (out / f"{stem}.html").write_text(page.content(), encoding="utf-8")
    except Exception:
        pass


# ------------------------------------------------------------- engine

# Hook types (all optional):
#   identity_pick(qtext, options) -> index | None   mechanical pickers
#   select_extra(qtext, raw_opts) -> raw index | None  site dropdown rules
#   text_pre_answer(el, q, cfg, job) -> bool        cover letters etc.
#   park_re: compiled regex for free-text questions that must park
#   extra_block_pass(block, page, cfg, answers, job, scope)  e.g. rich text
#   harvest_extras(scope, out: list)                site question kinds
#   submit_ok_markers: tuple of confirmation phrases

Hooks = dict


class Engine:
    def __init__(self, style: FormStyle, find_scope: Callable,
                 *, identity_pick=None, select_extra=None,
                 text_pre_answer=None, park_re: re.Pattern = None,
                 extra_block_pass=None, harvest_extras=None,
                 submit_ok_markers: Tuple[str, ...] = ()):
        self.style = style
        self.find_scope = find_scope
        self.identity_pick = identity_pick or (lambda q, o: None)
        self.select_extra = select_extra or (lambda q, o: None)
        self.text_pre_answer = text_pre_answer or (lambda el, q, cfg, job: False)
        self.park_re = park_re
        self.extra_block_pass = extra_block_pass
        self.harvest_extras = harvest_extras
        self.submit_ok_markers = submit_ok_markers or (
            "application submitted", "application has been sent",
            "your application was sent", "application was sent")
        self.junk_re = re.compile(_JUNK_LABEL_BASE + (style.extra_junk or ""),
                                  re.I)
        self._last_beat = 0.0   # stdout heartbeat throttle (see _heartbeat)
        # grounded inference: set per application by set_context(); None
        # means the bank and the classifier are the only sources
        self.ctx = None
        self._block_picks: List[str] = []   # options chosen in this block
        self._last_pick: Optional[str] = None

    def set_context(self, cfg, job, resume_text: str, bank, *,
                    platform: str = "", applied_companies=(),
                    contact_email: str = "") -> None:
        """Give the engine everything a form may be answered from: the
        profile facts, the resume submitted for THIS job, the site's
        answer bank (the other boards' are added automatically) and the
        employers already applied to."""
        try:
            self.ctx = resolver.build_context(
                cfg or {}, job or {}, resume_text or "", bank or [],
                platform or self.style.name, applied_companies or ())
            if contact_email and not self.ctx.profile.get("email"):
                self.ctx.profile["email"] = contact_email
        except Exception as e:      # inference is optional, never fatal
            print(f"    note: grounded answers unavailable ({str(e)[:60]})")
            self.ctx = None

    def answer_for(self, q, answers, options=None, kind: str = "text"):
        """The answer to one question: bank, then classifier, then
        grounded inference. An int is an index into `options`; a list is
        a multi-select. None parks."""
        if self.ctx is not None:
            self.ctx.need = ""      # only this question's own gap is named
        ans = match_question(q, answers) \
            or classify_form_answer(q, self.style.name)
        if ans is None and self.ctx is not None and q:
            try:
                ans = resolver.infer(q, options or [], self.ctx, kind)
            except Exception as e:  # a broken rule must not break a form
                print(f"    note: inference skipped ({str(e)[:60]})")
                return None
            if ans is not None:
                # what was decided and on what grounds -- never the value
                print(f"     inferred [{kind}] {q[:56]!r} ({self.ctx.why})")
        return ans

    def _need(self, message: str) -> "NeedsAnswers":
        """A park that also names the fact that would have answered it."""
        if self.ctx is not None and self.ctx.need:
            message += f" [needs: {self.ctx.need}]"
        return NeedsAnswers(message)

    @staticmethod
    def _first_option(ans):
        """A multi-select answer is only valid for one checkbox; for any
        other control its first item is the least-wrong reading."""
        if isinstance(ans, list):
            return ans[0] if ans else None
        return ans

    # ---------------------------------------------------- label reading

    def el_text(self, el) -> str:
        """Question/option text for a field, resilient to redesigned forms:
        label[for], wrapping label, nearby parent text, or aria-label.
        Character counters and helper chips are filtered out."""
        try:
            t = (el.evaluate(LABEL_JS) or "").strip()
            if t and not self.junk_re.match(t):
                return t
        except Exception:
            pass
        return ""

    def question_text(self, block) -> str:
        for sel in self.style.title_selectors:
            loc = block.locator(sel)
            if loc.count():
                txt = text(loc.first, timeout=1000)
                if txt and not self.junk_re.match(txt.strip()):
                    return txt
        try:
            t = (block.evaluate(QTEXT_JS) or "").strip()
            if t and not self.junk_re.match(t):
                return t
        except Exception:
            pass
        return ""

    def is_required(self, block) -> bool:
        req = block.locator("[aria-required='true'], [required]").count()
        if req:
            return True
        labels = block.locator("label, legend")
        for i in range(min(labels.count(), 6)):
            if text(labels.nth(i), timeout=800).rstrip().endswith("*"):
                return True
        return False

    def el_required(self, el, block) -> bool:
        """Requirement for ONE specific field: its own attributes and
        label first (a block can mix required and optional fields -- a
        block-wide check false-parks optional neighbors), the block
        check only as a fallback."""
        try:
            if (el.get_attribute("aria-required") == "true"
                    or el.get_attribute("required") is not None):
                return True
        except Exception:
            pass
        try:
            if self.field_label(block, el).rstrip().endswith("*"):
                return True
        except Exception:
            pass
        # the question the control belongs to (its fieldset, its label,
        # its form element), not the whole block: in the straggler sweep
        # the block IS the form, and one required field somewhere made
        # every optional checkbox beside it park as "required"
        try:
            own = el.locator(
                "xpath=ancestor::*[self::fieldset or self::label or "
                "@data-test-form-element][1]")
            if own.count():
                return self.is_required(own.first)
        except Exception:
            pass
        return self.is_required(block)

    def field_label(self, block, el) -> str:
        """Best question text for one specific field: its own label[for=id],
        wrapping label / nearby text, aria-label, or placeholder -- falling
        back to the block's question."""
        fid = el.get_attribute("id") or ""
        if fid:
            try:
                lab = block.locator(f"label[for='{fid}']")
                if lab.count():
                    t = text(lab.first, timeout=800)
                    if t:
                        return t
            except Exception:
                pass
        near = self.el_text(el)
        if near:
            return near
        al = el.get_attribute("aria-label") or ""
        if al:
            return al
        ph = el.get_attribute("placeholder") or ""
        if ph:
            return ph
        return self.question_text(block)

    # ---------------------------------------------------- footer / steps

    def footer_button(self, page):
        """Advance/submit control, scoped to the form. Prefers the
        language-independent submit anchor when the site has one, then the
        label chain. Visible and enabled only -- hidden duplicates trap
        .first clicks."""
        scope = self.find_scope(page)
        where = scope if scope is not None else page
        if self.style.submit_anchor:
            try:
                sub = where.locator(self.style.submit_anchor)
                for i in range(min(sub.count(), 4)):
                    b = sub.nth(i)
                    if b.is_visible() and b.is_enabled():
                        return self.style.submit_anchor_label, b
            except Exception:
                pass
        for label in self.style.footer_labels:
            if label == "Done":   # only a valid footer target post-submit
                continue
            btn = where.locator(f"button[aria-label='{label}']")
            if not btn.count():
                btn = where.get_by_role("button", name=label, exact=False)
            for i in range(min(btn.count(), 4)):
                b = btn.nth(i)
                try:
                    if b.is_visible() and b.is_enabled():
                        return label, b
                except Exception:
                    continue
        return None, None

    # "3/5 pages": the form's own word on where it is
    PAGE_COUNTER_RE = re.compile(r"^\s*\d+\s*/\s*\d+\s*pages?\s*$", re.I)

    def step_signature(self, page) -> tuple:
        """Progress fingerprint: footer label, the page counter, the
        questions on screen and the ordered visible field labels.
        (Field labels alone were too coarse: every page of yes/no
        questions reads ('Next', ('Yes', 'No', 'Yes', 'No')), so the page
        after a page of yes/no questions was taken for the same page --
        clicked before it was filled, then given up as 'not advancing'.)
        """
        scope = self.find_scope(page)
        if scope is None:
            return ("none",)
        labels, asked, seen = [], [], set()
        try:
            fields = scope.locator(
                "input:visible, select:visible, textarea:visible")
            for i in range(min(fields.count(), 10)):
                f = fields.nth(i)
                labels.append(self.field_label(scope, f)[:30])
                if f.get_attribute("type") != "radio":
                    continue
                name = f.get_attribute("name") or ""
                if name in seen:
                    continue          # one entry per group
                seen.add(name)
                # a radio's own label is its option ("Yes"); what tells
                # two pages of yes/no questions apart is the question
                q = (f.get_attribute("aria-label") or "").strip(" •*\t")
                if len(q) <= 8:
                    grp = f.locator("xpath=ancestor::fieldset[1]")
                    if grp.count():
                        q = self.question_text(grp.first)
                asked.append(q[:70])
        except Exception:
            pass
        counter = ""
        try:
            mark = scope.get_by_text(self.PAGE_COUNTER_RE).first
            if mark.count():
                counter = text(mark, timeout=500)[:20]
        except Exception:
            pass
        label, _ = self.footer_button(page)
        return (label, counter, tuple(asked), tuple(labels))

    def collect_errors(self, page) -> List[str]:
        errs = []
        modal = self.find_scope(page)
        if modal is None:
            return errs
        msgs = modal.locator(self.style.error_selectors)
        for i in range(min(msgs.count(), 5)):
            t = text(msgs.nth(i), timeout=800)
            if t:
                errs.append(t)
        return errs

    def submit_confirmed(self, page) -> bool:
        try:
            low = (page.locator("body").inner_text(timeout=3000)
                   or "")[:6000].lower()
            return any(m in low for m in self.submit_ok_markers)
        except Exception:
            return False

    # ---------------------------------------------------- field filling

    def click_radio(self, target, grp):
        try:
            rid = target.get_attribute("id") or ""
            lab = grp.locator(f"label[for='{rid}']").first if rid else None
            if lab is not None and lab.count():
                lab.click(timeout=5000)
            else:
                target.click(timeout=5000)
        except Exception:
            try:
                target.click(timeout=5000, force=True)
            except Exception:
                try:
                    target.evaluate("el => el.click()")
                except Exception:
                    raise SkipJob("radio unclickable")

    def fill_radio_group(self, grp, answers, cfg=None, job=None) -> bool:
        """One single-choice question: options -> answer bank -> best
        option. Resume/document-selector groups are auto-answered
        (mechanical choice). Returns True (radio pass always acts)."""
        qtext = self.question_text(grp)
        radios = grp.locator("input[type='radio']")
        options, els = [], []
        for i in range(radios.count()):
            r = radios.nth(i)
            label_text = self.el_text(r)
            options.append(label_text)
            els.append(r)
        # a radio with an EMPTY label reads as its container's text (the
        # question plus every other option): that is not an option
        options = ["" if qtext and len(o) > len(qtext) + 5
                   and qtext[:50] in o else o for o in options]
        options_clean = [o for o in options if o]
        if not options_clean:
            raise SkipJob("radio options unreadable")
        # Picks below index the CLEAN list (blank labels dropped), but
        # els[] holds every radio -- map clean -> raw or one unreadable
        # label shifts every later pick onto the wrong option.
        clean_idx = [i for i, o in enumerate(options) if o]
        words = self.style.resume_words
        looks_like_docs = sum(
            1 for o in options_clean
            if any(w in o.lower() for w in words)) >= max(1,
                                                          len(options_clean) - 1)
        if looks_like_docs and cfg is not None:
            idx = pick_doc_option(
                options_clean, cfg,
                prefer_default_marker=self.style.prefer_default_doc_marker,
                job=job)
            if idx is not None:
                self.click_radio(els[clean_idx[idx]], grp)
                return True
        ident = self.identity_pick(qtext, options_clean)
        if ident is not None:
            self.click_radio(els[clean_idx[ident]], grp)
            return True
        # EEO/demographic questions are voluntary: decline is the
        # researched default -- never select an actual demographic.
        if EEO_RE.search(qtext):
            dec = decline_option(options_clean)
            if dec is not None:
                self.click_radio(els[clean_idx[dec]], grp)
                return True
            # no decline offered: an explicit banked answer (the user chose
            # to answer this employer's EEO form) beats parking
            banked = match_question(qtext, answers)
            if banked is not None:
                idx = best_option(banked, options)
                if idx is not None:
                    self.click_radio(els[idx], grp)
                    return True
            raise NeedsAnswers(f"{qtext or 'EEO question'} "
                               f"(no decline option; options: "
                               f"{options_clean[:6]})")
        ans = self.answer_for(qtext, answers, options_clean, "choice")
        if ans is None:
            raise self._need(f"{qtext or 'unnamed choice'} "
                             f"(options: {options_clean[:6]})")
        if ans == DECLINE:
            dec = decline_option(options_clean)
            if dec is None:
                raise self._need(f"{qtext} (no decline option; options: "
                                 f"{options_clean[:6]})")
            self._last_pick = options_clean[dec]
            self.click_radio(els[clean_idx[dec]], grp)
            return True
        if isinstance(ans, int):
            # the inference chose an option the answer bank cannot express
            # ("1-3 years", a range that holds a year count)
            self._last_pick = options_clean[ans]
            self.click_radio(els[clean_idx[ans]], grp)
            return True
        ans = self._first_option(ans)
        # "Yes, I am a U.S. citizen" / "Yes, I am a permanent resident":
        # a bare Yes must not tick whichever claim comes first
        handled, claimed = resolver.option_for(qtext, ans, options_clean,
                                               self.ctx)
        if handled:
            if claimed is None:
                raise self._need(f"{qtext} (options: {options_clean[:6]})")
            self._last_pick = options_clean[claimed]
            self.click_radio(els[clean_idx[claimed]], grp)
            return True
        idx = None if ans is None else best_option(ans, options)
        if idx is None and isinstance(ans, str):
            # "I Accept" banked for a checkbox, met by a Yes/No question
            agree = agreement_option(ans, options_clean)
            if agree is not None:
                self._last_pick = options_clean[agree]
                self.click_radio(els[clean_idx[agree]], grp)
                return True
        if idx is None:
            raise self._need(f"{qtext} (options: {options_clean})")
        self._last_pick = options[idx]
        self.click_radio(els[idx], grp)
        return True

    def _label_without_options(self, sel) -> str:
        """A dropdown's label minus its own option texts."""
        try:
            return (sel.evaluate(LABEL_NO_OPTIONS_JS) or "").strip()
        except Exception:
            return ""

    def fill_select(self, sel, block, answers):
        """Dropdown. Phone country-code dropdowns default to US and are
        never fatal; everything else needs a banked answer if required.
        Returns False when the desired option was already selected (the
        straggler sweep then costs no pause)."""
        raw = [o.strip() for o in sel.locator("option").all_inner_texts()]
        opts = [o for o in raw
                if o and not re.match(r"^(select|choose)\b", o, re.I)]
        if not opts:
            return False
        def pick(i):
            try:
                current = sel.locator("option:checked").inner_text(
                    timeout=800).strip()
                if current == raw[i]:
                    return False
            except Exception:
                pass
            sel.select_option(index=i)
            return True

        if all(re.match(r"^\+", o) for o in opts):  # country dialing codes
            for i, o in enumerate(raw):
                if "united states" in o.lower():
                    return pick(i)
            return False
        qtext = self.field_label(block, sel)
        plain = self._label_without_options(sel)
        if plain:
            qtext = plain    # the question, not the option list glued to it
        ident = self.identity_pick(qtext, raw)
        if ident is not None:
            return pick(ident)
        looks_codes = (len(opts) > 15 and
                       sum(1 for o in opts if re.search(r"\(\+\d+\)", o))
                       > len(opts) * 0.6) \
            or re.search(r"country\s*code", qtext, re.I)
        if looks_codes:
            for i, o in enumerate(raw):
                if "united states" in o.lower():
                    return pick(i)
            for i, o in enumerate(raw):
                if re.search(r"\(\+1\)\s*$", o.strip()):
                    return pick(i)
            return False
        if re.search(r"^\s*country\b|\bwhich country\b", qtext, re.I):
            for i, o in enumerate(raw):
                if "united states" in o.lower():
                    return pick(i)
        extra = self.select_extra(qtext, raw)
        if extra is not None:
            return pick(extra)
        # EEO dropdowns: decline option if present, else banked, else park
        if EEO_RE.search(qtext):
            for i, o in enumerate(raw):
                if any(k in o.lower() for k in DECLINE_TERMS):
                    return pick(i)
            banked = match_question(qtext, answers)
            if banked is not None:
                idx = best_option(banked, raw)
                if idx is not None:
                    return pick(idx)
            if not self.el_required(sel, block):
                return
            raise NeedsAnswers(f"{qtext} (no decline option; options: "
                               f"{opts[:6]})")
        # the inference indexes the NON-BLANK options: keep the map to raw
        numbered = [(i, o) for i, o in enumerate(raw) if o.strip()]
        ans = self.answer_for(qtext, answers, [o for _, o in numbered],
                              "select")
        if isinstance(ans, int):
            return pick(numbered[ans][0])
        ans = self._first_option(ans)
        if ans is None:
            if not self.el_required(sel, block):
                return False  # optional unanswered dropdown
            raise self._need(f"{qtext or 'dropdown'} (options: {opts[:8]})")
        handled, claimed = resolver.option_for(qtext, ans, [o for _, o in numbered],
                                               self.ctx)
        if handled:
            if claimed is None:
                raise self._need(f"{qtext} (options: {opts[:8]})")
            return pick(numbered[claimed][0])
        idx = best_option(ans, raw)
        if idx is None:
            agree = agreement_option(ans, opts)
            if agree is not None:
                idx = raw.index(opts[agree])
        if idx is None:
            raise self._need(f"{qtext} (options: {opts[:8]})")
        return pick(idx)

    def fill_checkable(self, el, block, answers):
        """One checkbox / toggle with its own label. 'Select all that
        apply' lists are supported: a banked list answer checks every
        matching option. Unmatched boxes are left untouched -- never
        guessed."""
        role = (el.get_attribute("role") or "").lower()
        ac = (el.get_attribute("aria-autocomplete") or "").lower()
        if role == "combobox" or ac in ("list", "both", "inline"):
            return False  # handled by the typeahead/combobox pass
        q = self.field_label(block, el)
        if not q or re.fullmatch(r"(?:on|off|yes|no|select(?:ed)?)",
                                 q.strip(), re.I):
            # a switch's label is its state ("Off"); the question is the block's
            q = self.question_text(block)
        ans = self.answer_for(q, answers, None, "checkbox")
        if ans == DECLINE:
            ans = None            # never tick a demographic box
        if block.locator("input[type='checkbox']").count() > 1:
            # shared question for a group of options; the answer is a list
            shared = self.question_text(block)
            labels = [x for x in (self.el_text(c) for c in
                                  block.locator("input[type='checkbox']").all())
                      if x]
            picks = None
            if shared:
                picks = match_question(shared, answers)
                if picks is None and self.ctx is not None:
                    got = resolver.infer(shared, labels, self.ctx,
                                         "multiselect")
                    if isinstance(got, list) and got:
                        picks = "; ".join(got)
            # The list IS the user's whole answer to the question. An
            # option not on it is one they did not pick -- not a required
            # box the bank forgot (that used to park every tick-list
            # question whose options were not all banked).
            if picks is not None and any(label_in_list(x, picks)
                                         for x in labels):
                if not label_in_list(q, picks):
                    return False
                ans = "Yes"
        if ans is None:
            # a REQUIRED checkbox with no banked answer must park (the
            # form would stall as 'form not advancing'), optional ones
            # stay untouched
            if self.el_required(el, block):
                raise self._need(f"{q or 'required checkbox'} "
                                 f"(no banked answer)")
            return
        want = truthy(ans)
        try:
            # Unified state check: either signal counts as "on". Trusting
            # only aria-checked double-toggles when the attribute is stale.
            is_on = (el.get_attribute("aria-checked") == "true") or \
                el.is_checked()
            if is_on != want:
                el.click(timeout=4000)
                return True
            return False
        except Exception:
            fid = el.get_attribute("id") or ""
            if fid:
                lab = block.locator(f"label[for='{fid}']").first
                if lab.count():
                    lab.click(timeout=4000)
                    return True
        return False

    def fill_combo(self, el, block, page, answers, lookup=None):
        """Typeahead / multi-select chips. List answers add every item.
        Returns True (combos are rare; always treated as a change)."""
        q = self.field_label(block, el)
        plain = self._label_without_options(el)
        if plain:
            q = plain    # the question, not the suggestion list glued to it
        ans = self.answer_for(q, answers, None, "combo")
        if isinstance(ans, list):
            ans = self._first_option(ans)
        if ans is None and not self.is_required(block):
            return False
        if ans is None:
            raise self._need(f"{q or 'typeahead'}")
        items = split_list(str(ans)) or [str(ans)]
        try:
            if (el.input_value(timeout=1000) or "").strip() == items[0]:
                return False     # already holds it (the whole-form sweep)
        except Exception:
            pass
        where = lookup or page
        try:
            el.click(timeout=4000)
            for it in items:
                el.fill(it, timeout=5000)
                page.wait_for_timeout(1200)
                dropdown = where.locator(self.style.combo_dropdown_selector)
                if dropdown.count():
                    # Read what the platform offers BEFORE committing:
                    # ArrowDown+Enter selects the first suggestion, and
                    # two similar entries (schools, employers) make that
                    # a guessed answer. Require a confident match.
                    from rapidfuzz import fuzz
                    first = ""
                    try:
                        # the first OPTION, not the listbox container
                        # (whose text is every suggestion run together)
                        opt_loc = dropdown.first.locator("[role=option], li")
                        target = opt_loc.first if opt_loc.count() \
                            else dropdown.first
                        first = text(target, timeout=800).strip()
                    except Exception:
                        pass
                    if first:
                        score = fuzz.token_set_ratio(it.lower(),
                                                     first.lower())
                        if score < 85 and it.lower() not in first.lower():
                            raise NeedsAnswers(
                                f"{q or 'typeahead'}: '{it}' -- platform "
                                f"offers '{first[:40]}' first; bank the "
                                f"exact entry")
                    el.press("ArrowDown")
                    page.wait_for_timeout(400)
                    el.press("Enter")
                else:
                    el.press("Tab")
            return True
        except NeedsAnswers:
            raise
        except Exception as e:
            raise NeedsAnswers(f"{q} (typeahead failed: {str(e)[:60]})")

    def _fill_val(self, el, value) -> bool:
        """Fill a text field unless it already holds the right value."""
        try:
            if (el.input_value(timeout=1500) or "") == str(value):
                return False
        except Exception:
            pass
        try:
            etype = (el.evaluate("e => e.type") or "").lower()
            # <input type='date'> rejects anything but YYYY-MM-DD --
            # normalize common banked formats or park with guidance
            if etype == "date":
                norm = _normalize_date(str(value))
                if norm is None:
                    raise NeedsAnswers(
                        f"date field needs YYYY-MM-DD (banked: "
                        f"'{str(value)[:30]}')")
                value = norm
            if etype == "number":
                # a number box takes a figure only: keep the figure of
                # "2 years", never let a phrase reach the browser
                m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*"
                                 r"(?:years?|yrs?)?\s*", str(value), re.I)
                if m is None:
                    raise NeedsAnswers(
                        f"{getattr(self, '_field_q', '') or 'this field'} "
                        f"(a number is needed here; the answer on file is "
                        f"'{str(value)[:40]}')")
                value = m.group(1)
        except NeedsAnswers:
            raise
        except Exception:
            pass
        el.fill(str(value), timeout=5000)
        return True

    @staticmethod
    def _is_textarea(el) -> bool:
        """True when the field is a <textarea>, not a one-line input."""
        try:
            return (el.evaluate("e => e.tagName") or "").lower() == "textarea"
        except Exception:
            return False

    def fill_text_field(self, el, block, answers, cfg=None, job=None):
        """Returns False when the field already held the right value (the
        double straggler sweep then costs no pause)."""
        if self.style.skip_contact_ids:
            iid = (el.get_attribute("id") or "").lower().replace("-", "")
            if "phonenumber" in iid or "homecity" in iid:
                return False  # already handled by the contact pre-pass
        role = (el.get_attribute("role") or "").lower()
        ac = (el.get_attribute("aria-autocomplete") or "").lower()
        if role == "combobox" or ac in ("list", "both", "inline"):
            return False  # handled by the typeahead/combobox pass
        q = self.field_label(block, el)
        self._field_q = q      # named by _fill_val when it has to park
        # mechanical identity fields from config (EN + ES form labels) --
        # for a bare caption only: anything more is a question, and the
        # full rules know that 'City, State' asks for more than the city
        if cfg and resolver.is_plain_caption(q):
            p = cfg.get("profile") or {}
            if re.search(r"first\s*name|nombre\b", q, re.I) \
                    and p.get("first_name"):
                return self._fill_val(el, p["first_name"])
            if re.search(r"last\s*name|surname|family\s*name|apellido",
                         q, re.I) and p.get("last_name"):
                return self._fill_val(el, p["last_name"])
            if (re.search(r"\bphone\b|\bmobile\b|tel[eé]fono|m[oó]vil",
                          q, re.I) and p.get("phone")
                    and not resolver._OTHER_NUMBER.search(q)):
                return self._fill_val(el, p["phone"])
            if re.search(r"\bcity\b|ciudad", q, re.I) and p.get("city"):
                return self._fill_val(el, p["city"])
        # banked answers always win -- that's also how the user un-parks a
        # free-text question (add it to the answers file)
        ans = match_question(q, answers)
        if ans == DECLINE:
            ans = None
        if ans is None:
            # site hook: cover letters / generated answers (Handshake).
            # Never inside a self-identification block: "why are you
            # being asked to complete this form?" is not a 'why us?'
            if self.text_pre_answer is not None and not EEO_RE.search(q) \
                    and self.text_pre_answer(el, q, cfg, job):
                return True
            ans = classify_form_answer(q, self.style.name)
        if ans == DECLINE:
            # the marker means "pick the decline option": a text box has
            # none, and it used to be typed into the box verbatim
            ans = None
        if ans is not None:
            # a bare Yes/No banked for an explain/describe textarea is a
            # stray entry (a radio's answer saved against its follow-up
            # prompt) -- park rather than submit a one-word essay
            if self._is_textarea(el) and EXPLAIN_RE.search(q) \
                    and ans.strip().lower() in ("yes", "no"):
                raise NeedsAnswers(f"{q or 'explain question'} "
                                   f"(needs your words, not a bare "
                                   f"'{ans.strip()}')")
            return self._fill_val(el, ans)
        # "If yes, list them here:" under a question answered No does
        # not apply -- an empty required box would stall the form
        if re.match(r"^\s*if yes\b", q, re.I) and self._parent_was_no():
            return self._fill_val(el, "N/A")
        # grounded inference from the profile facts, the resume and the
        # application history (never for an essay: those need your words)
        kind = "textarea" if self._is_textarea(el) else \
            (el.get_attribute("type") or "text").lower()
        ans = self.answer_for(q, answers, None, kind)
        if ans == DECLINE:
            # the classifier's marker again (see above): never typed
            ans = None
        if isinstance(ans, (str, int)) and not (
                kind == "textarea" and EXPLAIN_RE.search(q)):
            return self._fill_val(el, str(ans))
        # free-text questions with no banked answer must never be auto-
        # written (site opt-in via park_re)
        if self.park_re and self.park_re.search(q):
            raise self._need(f"{q or 'free-text question'} "
                             f"(needs your words)")
        required = (el.get_attribute("aria-required") == "true"
                    or el.get_attribute("required") is not None
                    or q.rstrip().endswith("*"))
        if required:
            raise self._need(f"{q or 'required text field'}")
        return False

    def _parent_was_no(self) -> bool:
        """Every yes/no question in this block was answered No, so an
        'If yes, ...' follow-up does not apply."""
        picks = [p.strip().lower() for p in self._block_picks]
        yes = [p for p in picks if re.match(r"^(?:yes|i agree|i accept)\b", p)]
        no = [p for p in picks if re.match(r"^(?:no\b|i (?:do not|don't|have not))", p)]
        return bool(no) and not yes

    def _heartbeat(self, note: str, force: bool = False):
        """Cheap progress print for the runner's stall watchdog, which
        kills workers whose stdout stays silent for 10 min: a long
        multi-step form can out-last that between job-start and result
        prints. Throttled to one line per 30 s unless forced."""
        now = time.monotonic()
        if force or now - self._last_beat >= 30:
            self._last_beat = now
            print(f"    form: {note}")

    def _inside_handled(self, el) -> bool:
        """True inside a container the site's own code fills (Handshake's
        document picker): such a box is not a question."""
        css = self.style.combo_handled_within
        if not css:
            return False
        try:
            found = el.evaluate("e => !!e.closest(" + json.dumps(css) + ")")
            return found is True
        except Exception:
            return False

    @staticmethod
    def _shown(block, el) -> bool:
        """On screen: the control itself or its own label (a styled
        checkbox keeps its native input hidden). Unreadable -> on screen."""
        try:
            if el.is_visible():
                return True
        except Exception:
            return True
        try:
            fid = el.get_attribute("id") or ""
            if fid:
                lab = block.locator(f"label[for='{fid}']")
                if lab.count() and lab.first.is_visible():
                    return True
            return el.evaluate(
                "e => { const l = e.closest('label'); return !!l && "
                "!!(l.offsetWidth || l.offsetHeight "
                "|| l.getClientRects().length); }")
        except Exception:
            return True

    @staticmethod
    def _shown_box(loc) -> bool:
        try:
            return loc.is_visible()
        except Exception:          # not a page element (a frame, say)
            return True

    def fill_block(self, block, page, cfg, answers, job, scope=None,
                   skip_radios=False):
        """Fill EVERY field in a question block, whatever mix it contains:
        radio groups (one per fieldset), dropdowns, toggle switches,
        checkbox lists, typeaheads, and text/number/email/date fields.
        What the form is hiding (another step, a branch not taken) is left
        alone: it cannot be filled, and its question is not being asked."""
        from .safety import micro

        def beat(note: str = ""):
            """micro pause + throttled watchdog heartbeat (per field)."""
            micro()
            self._heartbeat(note or "field filled")

        try:
            n = block.locator("input, select, textarea").count()
        except Exception:
            n = 0
        # one line per block pass (>= one per form step) keeps the
        # runner's stdout-silence watchdog fed during long forms
        self._heartbeat(f"step, {n} field(s)", force=True)
        self._block_picks = []
        self._last_pick = None
        # 1. radio groups -- each fieldset is its own single-choice question
        if not skip_radios:
            groups = []
            fieldsets = block.locator("fieldset")
            for i in range(fieldsets.count()):
                fs = fieldsets.nth(i)
                if not fs.locator("input[type='radio']").count():
                    continue
                if not self._shown_box(fs):
                    continue
                groups.append(fs)
            if not groups and block.locator("input[type='radio']").count() \
                    and self._shown_box(block):
                groups.append(block)
            for grp in groups:
                if self.fill_radio_group(grp, answers, cfg, job=job):
                    beat("choice question answered")
                    if self._last_pick:
                        self._block_picks.append(self._last_pick)

        # 2. every dropdown in the block (country -> state chains included)
        sels = block.locator("select")
        for i in range(sels.count()):
            if not sels.nth(i).is_visible():
                continue
            if self.fill_select(sels.nth(i), block, answers):
                beat("dropdown answered")

        # 3. toggles and checkboxes (a switch is also type=checkbox --
        #    skip it in the second pass to avoid double-toggling)
        for kind in ("input[role='switch']", "input[type='checkbox']"):
            els = block.locator(kind)
            for i in range(els.count()):
                el = els.nth(i)
                if kind.endswith("checkbox']") and \
                        el.get_attribute("role") == "switch":
                    continue
                if not self._shown(block, el):
                    continue
                if self.fill_checkable(el, block, answers):
                    beat("toggle set")

        # 4. typeahead / multi-select chips
        combos = block.locator(self.style.combo_selector)
        if not combos.count() and self.style.combo_entity_fallback \
                and block.locator("[data-test*='entity-list']").count():
            combos = block.locator("input[type='text']")
        for i in range(combos.count()):
            el = combos.nth(i)
            if not el.is_visible():
                continue
            if self._inside_handled(el):
                continue    # the site's own code fills this box
            if self.fill_combo(el, block, page, answers, lookup=scope):
                beat("typeahead answered")

        # 5. plain inputs and textareas (all of them, not just the first)
        texts = block.locator(self.style.text_selector)
        for i in range(texts.count()):
            if not texts.nth(i).is_visible():
                continue
            if self.fill_text_field(texts.nth(i), block, answers, cfg=cfg,
                                    job=job):
                beat("text filled")

        # 6. site extras (e.g. Handshake rich-text editors)
        if self.extra_block_pass is not None:
            self.extra_block_pass(block, page, cfg, answers, job, scope)

    # ---------------------------------------------------- harvesting

    def harvest_questions(self, page) -> List[str]:
        """Every visible question on the open form (with options where
        present). Called when a submission parks or fails, so the whole
        form's questions land in answers_needed.log for future reference
        -- not just the one that blocked."""
        out: List[str] = []
        try:
            scope = self.find_scope(page)
            if scope is None:
                return out
            if self.harvest_extras is not None:
                self.harvest_extras(scope, out)
            groups = []
            fieldsets = scope.locator("fieldset")
            for i in range(fieldsets.count()):
                fs = fieldsets.nth(i)
                if fs.locator("input[type='radio']").count():
                    groups.append(fs)
            if not groups and scope.locator("input[type='radio']").count():
                groups.append(scope)
            for grp in groups:
                q = self.question_text(grp)
                radios = grp.locator("input[type='radio']")
                opts = [o for o in (self.el_text(radios.nth(i))
                                    for i in range(radios.count())) if o]
                out.append(f"{q or 'unnamed choice'}"
                           + (f" (options: {opts[:6]})" if opts else ""))
            sels = scope.locator("select")
            for i in range(sels.count()):
                q = self.field_label(scope, sels.nth(i))
                opts = [o.strip() for o in
                        sels.nth(i).locator("option").all_inner_texts()
                        if o.strip()][:6]
                out.append(f"{q or 'dropdown'} (options: {opts})")
            texts = scope.locator("input[type='text']:visible, "
                                  "input[type='number']:visible, "
                                  "textarea:visible")
            for i in range(texts.count()):
                q = self.field_label(scope, texts.nth(i))
                if q:
                    out.append(q)
        except Exception:
            pass
        return out
