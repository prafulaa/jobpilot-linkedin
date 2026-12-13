"""Unified answer bank logic: fuzzy-match form questions to answers YAML.
Used by both LinkedIn and Handshake pipelines with customizable thresholds.
"""
import re
import threading
from pathlib import Path
from typing import List, Optional, Set, Tuple

import yaml
from rapidfuzz import fuzz

QUESTION_THRESHOLD = 85   # bank question must match this closely
OPTION_THRESHOLD = 70     # a form option must match a banked answer this closely

_KEY_STOP = {
    "this", "that", "with", "from", "have", "what", "when",
    "your", "you", "are", "the", "and", "for", "about",
    "company", "employer", "organization", "position", "team"
}


_ANSWERS_CACHE_LOCK = threading.Lock()
_ANSWERS_CACHE: dict[Path, tuple[int, int, List[Tuple[str, str]]]] = {}


def load_answers(path: Path) -> List[Tuple[str, str]]:
    if not path.exists():
        return []
    key = path.resolve()
    try:
        st = key.stat()
    except OSError:
        st = None
    if st is not None:
        with _ANSWERS_CACHE_LOCK:
            hit = _ANSWERS_CACHE.get(key)
            if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
                return list(hit[2])
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as e:
        print(f"  WARNING: {path.name} is malformed ({str(e)[:80]})."
              f" Loading an EMPTY answer bank -- every form question"
              f" will park until it is fixed.")
        return []
    # A hand-edited bank may have a mapping/scalar root or stray
    # non-dict entries; a crash here would kill every worker process
    # instead of parking jobs with an actionable message.
    if not isinstance(data, list):
        print(f"  WARNING: {path.name} must be a LIST of question/answer"
              f" entries -- loading an EMPTY answer bank.")
        return []
    out = [
        (str(a["question"]).strip().lower(), str(a["answer"]).strip())
        for a in data
        if isinstance(a, dict) and a.get("question")
        and a.get("answer") is not None
    ]
    if st is not None:
        with _ANSWERS_CACHE_LOCK:
            if len(_ANSWERS_CACHE) >= 16:
                _ANSWERS_CACHE.clear()
            _ANSWERS_CACHE[key] = (st.st_mtime_ns, st.st_size, list(out))
    return out


def load_answers_layered(path: Path,
                         shared_path: Optional[Path] = None) -> List[Tuple[str, str]]:
    """Load site answers first, then non-conflicting shared answers."""
    site = load_answers(path)
    if not shared_path or not shared_path.exists():
        return site
    seen = {q for q, _ in site}
    shared = load_answers(shared_path)
    return site + [(q, a) for q, a in shared if q not in seen]


def _clean(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"\*+$", "", text).strip()          # required asterisks
    text = re.sub(r"\(.*?\)", " ", text)              # parenthetical hints
    text = re.sub(r"[^a-z0-9+#.\s]", " ", text)       # stray punctuation
    return re.sub(r"\s+", " ", text).strip()


def _key_tokens(text: str) -> Set[str]:
    return {
        w.strip('.') for w in _clean(text).split()
        if len(w.strip('.')) >= 5 and w.strip('.') not in _KEY_STOP
    }


# Token-set similarity ignores extra words and word order. Keep questions
# about different time frames, negation, and employment facts distinct.
_QUALIFIERS = re.compile(
    r"\b(?:not|never|without|current(?:ly)?|now|future|previous(?:ly)?|"
    r"sponsor(?:ship)?|citizen(?:ship)?|clearance|\d+(?:\.\d+)?)\b"
)
# "don't", "aren't"... are negations; match them with the "not" forms.
_CONTRACTION = re.compile(r"\b(\w+)n['’]t\b")

_QUALIFIER_ALIASES = {"currently": "current"}

# Real form questions carry provenance prefixes; they are not part of the
# subject and must not leak into experience-topic tokens.
_FORM_PREFIX = re.compile(r"^\s*\((?:also on form|from failed form)\)\s*", re.IGNORECASE)


def _qualifiers(question: str) -> Set[str]:
    """Qualifier words that must agree between form and bank questions."""
    text = _CONTRACTION.sub(r"\1 not", question.lower())
    return {_QUALIFIER_ALIASES.get(q, q) for q in _QUALIFIERS.findall(text)}


def _experience_subject(question: str):
    """Retain short technology names and distinctions such as paid vs academic."""
    words = re.findall(r"[a-z0-9.+#]+", _FORM_PREFIX.sub("", question).lower())
    if not ({"years", "year", "yrs"} & set(words)):
        return None
    filler = set("how many year years yrs do you have of in with experience working work "
                 "what is your number please enter the total using a an".split())
    return frozenset(w.strip(".") for w in words if w not in filler and w.strip("."))


def match_question(
    question: str,
    answers: List[Tuple[str, str]],
    threshold: int = QUESTION_THRESHOLD
) -> Optional[str]:
    q = _clean(question)
    qkeys = _key_tokens(question)
    best_score, best_ans = 0.0, None
    qualifiers = _qualifiers(question)
    subject = _experience_subject(question)
    for bank_q, ans in answers:
        if subject != _experience_subject(bank_q):
            continue
        if qualifiers != _qualifiers(bank_q):
            continue
        bank_q = _clean(bank_q)
        if q == bank_q:
            return ans
        score = max(fuzz.token_set_ratio(q, bank_q),
                    fuzz.token_sort_ratio(q, bank_q))
        if score >= threshold:
            # subset-overlap inflation guard: "years of Kubernetes experience"
            # must not match generic "work experience" -- penalize meaningful tokens
            missing = len(qkeys - _key_tokens(bank_q))
            score -= 25 * missing
        if score > best_score:
            best_score, best_ans = score, ans
    return best_ans if best_score >= threshold else None


def best_option(
    answer: str,
    options: List[str],
    threshold: int = OPTION_THRESHOLD
) -> Optional[int]:
    """Index of the form option that best matches a banked answer.
    Both sides are normalized first.
    """
    a = _clean(answer)
    for i, opt in enumerate(options):
        if a == _clean(opt):
            return i
    best_score, best_idx = 0.0, None
    for i, opt in enumerate(options):
        o = _clean(opt)
        score = max(fuzz.token_set_ratio(a, o), fuzz.ratio(a, o))
        if score > best_score:
            best_score, best_idx = score, i
    # Multi-word proper-noun answers (school/employer names) must not latch
    # onto an option that only shares a generic word like "university".
    floor = 90 if len(a.split()) >= 3 else threshold
    return best_idx if best_score >= floor else None


def agreement_option(answer: str, options: List[str]) -> Optional[int]:
    """'I Accept' / 'I agree' was banked for a checkbox; met by a plain
    Yes/No question it means the plain Yes. The index of that option, or
    None when the answer is not an agreement or the form has no plain
    Yes."""
    a = (answer or "").strip()
    if not a or _clean(a) in ("yes", "no") or not truthy(a):
        return None
    for i, opt in enumerate(options or []):
        if _clean(opt) == "yes":
            return i
    return None


_TRUTHY = ("yes", "y", "true", "1", "i accept", "accept", "agreed",
           "i agree", "i acknowledge", "acknowledge", "acknowledged",
           "i understand", "i confirm", "confirm", "i consent", "consent")


def truthy(answer: str) -> bool:
    """A banked 'I Accept' / 'I agree' means the box stays CHECKED (it
    used to read as false and un-ticked privacy consents)."""
    a = (answer or "").strip().lower().strip(".")
    return a in _TRUTHY
