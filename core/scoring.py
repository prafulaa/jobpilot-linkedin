"""Shared job scoring: one implementation for both sites.

Replaces the copy-pasted score_job() from li/triage.py and hs/triage.py
with a calibrated version:

- word-boundary skill matching with an alias map ('java' no longer
  matches 'javascript'; 'js' matches javascript; 'power bi' matches
  'powerbi'), optional per-skill weights via scoring.skill_weights
- graduated title score: exact keyword phrase 15 / strong token overlap
  8 / partial 3 (was all-or-nothing 15 on full-phrase substring)
- resume keywords keep multi-word terms (bigrams like 'active
  directory', 'power bi') and match on word boundaries with plural
  tolerance, over a stronger stopword list
- honest recency table ('30+ days' is stale, unknown age is near-zero;
  both used to outscore '1 week')
- junk-title penalty for mass-hiring / staffing-agency postings
- near-duplicate detection so the same posting found by three searches
  consumes one queue slot, not three

Score shape is unchanged (0-100, threshold from scoring.threshold) so
queues stay comparable across the switch.
"""
import re
from collections import Counter
from functools import lru_cache
from typing import List, Optional, Tuple

# ---------------------------------------------------------------- terms

# canonical form for fuzzy skill spellings
ALIASES = {
    "js": "javascript",
    "node": "node.js",
    "nodejs": "node.js",
    "powerbi": "power bi",
    "powerbi.": "power bi",
    "ml": "machine learning",
    "restapi": "rest api",
    "cs": "c#",
    "cpp": "c++",
}

_TERM_CACHE: dict = {}


def term_pattern(term: str) -> "re.Pattern[str]":
    """Word-boundary regex for a skill/keyword, tolerant of plural forms
    and compact multi-word spellings ('power bi' == 'powerbi')."""
    t = ALIASES.get(term.strip().lower(), term.strip().lower())
    if t in _TERM_CACHE:
        return _TERM_CACHE[t]
    esc = re.escape(t)
    # in-term spaces match space/hyphen/nothing ('power bi' == 'power-bi'
    # == 'powerbi'); in-term hyphens and dots are optional likewise
    esc = esc.replace(r"\ ", r"[\s\-]*")
    esc = esc.replace(r"\-", r"[\s\-]*")
    esc = esc.replace(r"\.", r"\.?")
    if t.startswith("."):                     # '.net' matches 'asp.net' too
        rx = re.compile(esc + r"(?![\w+])", re.I)
    elif re.search(r"[a-z]$", t):             # words: plural + version
        rx = re.compile(r"\b" + esc + r"(?:\d[\d.]*)?(?:s|es)?\b", re.I)
    else:                                     # symbolic tails (c++, c#)
        rx = re.compile(r"(?<![\w+])" + esc + r"(?![\w+])", re.I)
    _TERM_CACHE[t] = rx
    return rx


def term_in(term: str, text: str) -> bool:
    return bool(term_pattern(term).search(text or ""))


# ---------------------------------------------------------------- skills

def match_skills(jd: str, skills: List[str]) -> List[str]:
    jd = jd or ""
    return [s for s in skills if term_in(s, jd)]


def resolve_track(cfg: dict, title: str = "",
                  search_group: str = "") -> Tuple[Optional[str], Optional[dict]]:
    """Resolve the matching career track by search_group or title keywords."""
    tracks = cfg.get("tracks") or {}
    if not isinstance(tracks, dict) or not tracks:
        return None, None
    sg = (search_group or "").strip()
    if sg:
        for tname, spec in tracks.items():
            if tname.casefold() == sg.casefold() and isinstance(spec, dict):
                return tname, spec
    kw_groups = {
        tname: (spec.get("keywords") or [])
        for tname, spec in tracks.items() if isinstance(spec, dict)
    }
    if kw_groups and title:
        pts, family = best_title_family(kw_groups, title)
        if pts > 0 and family in tracks and isinstance(tracks[family], dict):
            return family, tracks[family]
    return None, None


def skills_points(jd: str, cfg: dict,
                  track: Optional[dict] = None) -> Tuple[float, str]:
    track_skills = (track or {}).get("skills") if isinstance(track, dict) else None
    if isinstance(track_skills, dict) and track_skills:
        skills = [str(s) for s in track_skills if str(s).strip()]
        weights = track_skills
    elif isinstance(track_skills, list) and track_skills:
        skills = [str(s) for s in track_skills if str(s).strip()]
        weights = cfg.get("scoring", {}).get("skill_weights") or {}
    else:
        skills = [str(s) for s in cfg.get("scoring", {}).get("skills", [])]
        skills = [s for s in skills if s.strip()]
        weights = cfg.get("scoring", {}).get("skill_weights") or {}
    if not skills:
        return 0.0, "no skills configured"
    w = {s: max(0.1, float(weights.get(s, weights.get(s.lower(), 1.0)))) for s in skills}
    have = match_skills(jd, skills)
    # the 40-point budget is calibrated on the top-12 weighted skills:
    # with more configured, the extras must join the DENOMINATOR too or
    # 20 matched skills score ~66/40
    if len(skills) > 12:
        keep = set(sorted(skills, key=lambda s: w[s], reverse=True)[:12])
        have = [s for s in have if s in keep]
        denom = sum(w[s] for s in keep) or 1.0
    else:
        denom = sum(w.values()) or 1.0
    pts = 40.0 * sum(w[s] for s in have) / denom
    desc = f"skills {round(pts)}/40 ({', '.join(sorted(set(have), key=have.index))[:60] or 'none'})"
    return pts, desc


# ---------------------------------------------------------------- title

_TITLE_FILLER = {"junior", "senior", "entry", "level", "lead", "tier",
                 "sr", "jr", "associate", "i", "ii", "iii", "iv"}
# generic role nouns: 'IT Support Specialist' and 'IT Support Technician'
# are the same family -- for the strong-title tier only the distinguishing
# words (it, support) need to match
_ROLE_GENERIC = {"specialist", "technician", "engineer", "analyst",
                 "administrator", "operator", "coordinator", "consultant",
                 "developer", "representative", "clerk"}


def _fold(tok: str) -> str:
    """Crude plural fold so 'systems administrator' == 'system
    administrator'."""
    return tok[:-1] if len(tok) > 3 and tok.endswith("s") else tok


def _tokens(text: str, min_len: int = 2, drop_generic: bool = False) -> List[str]:
    drop = _TITLE_FILLER | (_ROLE_GENERIC if drop_generic else set())
    return [w for w in re.findall(r"[a-z][a-z+#\d]*",
                                  (text or "").lower())
            if len(w) >= min_len and w not in drop]


def _keyword_tokens(kw: str) -> List[str]:
    return [_fold(t) for t in _tokens(kw)]


@lru_cache(maxsize=512)
def _cached_drop_tokens(kw: str) -> Tuple[str, ...]:
    return tuple(_fold(t) for t in _tokens(kw, drop_generic=True))


def title_points(cfg: dict, title: str) -> Tuple[float, str]:
    """Exact keyword phrase beats strong token overlap beats partial."""
    t = (title or "").lower()
    phrases = [str(kw) for kws in cfg.get("search", {}).get(
        "keyword_groups", {}).values() for kw in kws]
    for kw in phrases:
        # word boundaries: 'java' must not earn exact-title points for
        # 'JavaScript Developer', nor 'support' for 'Customer Support'
        if term_in(str(kw), t):
            return 15.0, f"title exact '{str(kw)[:28]}'"
    tt = {_fold(x) for x in _tokens(title, drop_generic=True)}
    best, best_kw = 0.0, None
    for kw in phrases:
        kt = _cached_drop_tokens(str(kw))
        if not kt:
            continue
        overlap = sum(1 for x in kt if x in tt) / len(kt)
        if overlap > best:
            best, best_kw = overlap, str(kw)
    if best >= 0.75:
        return 8.0, f"title strong ~'{(best_kw or '')[:24]}'"
    if best >= 0.5:
        return 3.0, f"title partial ~'{(best_kw or '')[:24]}'"
    return 0.0, "title no match"


def best_title_family(keyword_groups: dict, title: str) -> Tuple[float, str]:
    """Return (best_title_points, group_name) in one pass over title tokens."""
    t = (title or "").lower()
    tt = None
    best, family = 0.0, "Outside target titles"
    for group, phrases in (keyword_groups or {}).items():
        strength = 0.0
        for kw in phrases:
            if term_in(str(kw), t):
                return 15.0, group
        if tt is None:
            tt = {_fold(x) for x in _tokens(title, drop_generic=True)}
        best_ov = 0.0
        for kw in phrases:
            kt = _cached_drop_tokens(str(kw))
            if not kt:
                continue
            ov = sum(1 for x in kt if x in tt) / len(kt)
            if ov > best_ov:
                best_ov = ov
        if best_ov >= 0.75:
            strength = 8.0
        elif best_ov >= 0.5:
            strength = 3.0
        if strength > best:
            best, family = strength, group
    return best, family


# ---------------------------------------------------------------- resume

STOPWORDS = {
    "the", "and", "for", "with", "you", "your", "our", "are", "not", "all",
    "any", "can", "will", "who", "whom", "this", "that", "these", "those",
    "from", "have", "has", "had", "was", "were", "been", "being", "into",
    "than", "then", "them", "they", "their", "there", "here", "when", "what",
    "where", "which", "while", "about", "above", "after", "again", "each",
    "few", "more", "most", "other", "some", "such", "only", "own", "same",
    "too", "very", "just", "also", "may", "might", "must", "shall", "should",
    "would", "could", "work", "working", "team", "teams", "role", "roles",
    "job", "jobs", "years", "year", "experience", "strong", "good", "great",
    "ability", "skills", "skill", "including", "include", "includes",
    "using", "use", "used", "new", "best", "plus", "etc", "within",
    "across", "one", "two", "three", "per", "via", "upon", "over", "under",
    "between", "requirements", "responsibilities", "qualifications",
    "preferred", "required", "company", "candidate", "candidates",
    "applicant", "opportunity", "position", "employment", "equal", "status",
    "race", "color", "religion", "sex", "gender", "sexual", "orientation",
    "national", "origin", "disability", "veteran", "age", "protect",
    "protected",
    # resume boilerplate that matched almost every posting
    "data", "project", "projects", "university", "college", "school",
    "gmu", "george", "mason", "course", "courses", "semester", "gpa",
    "email", "phone", "city", "state", "virginia", "united", "states",
    "degree", "bachelor", "bachelors", "associate", "internship", "fall",
    "spring", "summer", "january", "february", "march", "april", "june",
    "july", "august", "september", "october", "november", "december",
    "reference", "references", "objective", "summary", "education",
    "certified", "certificate",
}


def resume_keywords(text: str, limit: int = 60) -> List[str]:
    """Unigrams + repeated bigrams ('active directory', 'help desk'),
    filtered of boilerplate -- frequency-ranked."""
    if not text:
        return []
    raw = re.findall(r"[a-z.+#][a-z.+#\d]*", text.lower())
    tokens = [t for t in (tok.strip(".+#") or tok for tok in raw)
              if len(t) >= 2 and t not in STOPWORDS and not t.isdigit()]
    counts = Counter(tokens)
    pairs = Counter()
    for a, b in zip(tokens, tokens[1:]):
        # second word may be short: "power bi", "go lang" are real tool
        # phrases (previously "power bi" only survived as two accidental
        # neighbor unigrams)
        if len(a) >= 3 and len(b) >= 2:
            pairs[f"{a} {b}"] += 1
    bigrams = [bg for bg, c in pairs.most_common(limit // 3) if c >= 2]
    # a unigram already covered by a selected bigram must not also take a
    # slot: "active directory" in a JD would match both the bigram and
    # its component words, double-counting the overlap. (The old
    # `w not in bigrams` compared a word to two-word strings -- always
    # True, never filtered.)
    covered = {w for bg in bigrams for w in bg.split()}
    unigrams = [w for w, _ in counts.most_common(limit)
                if w not in covered]
    return (bigrams + unigrams)[:limit]


def resume_points(jd: str, resume_kws: List[str]) -> Tuple[float, str]:
    if not resume_kws:
        return 15.0, "resume none on file (neutral 15)"
    overlap = [w for w in resume_kws if term_in(w, jd)]
    denom = max(1, min(len(resume_kws), 25))
    pts = 30.0 * len(overlap) / denom
    return pts, f"resume {round(pts)}/30 ({len(overlap)}/{denom} kws)"


# ---------------------------------------------------------------- recency

def recency_points(posted: str) -> Tuple[float, str]:
    p = (posted or "").lower()
    if not p:
        return 2.0, "age unknown"
    if re.search(r"just now|minute|hour|today", p):
        return 15.0, "fresh"
    m = re.search(r"(\d+)\s*\+?\s*day", p)
    if m and (int(m.group(1)) >= 30 or "+" in p):
        # label the actual age: "1+ day" is stale, not literally "30+"
        return 2.0, f"{m.group(1)}{'+' if '+' in p else ''} days old"
    if "month" in p:
        return 2.0, "months old"
    if "day" in p:
        return 12.0, "days old"
    if "week" in p:
        return 7.0, "weeks old"
    return 2.0, "age unknown"


# ---------------------------------------------------------------- junk

JUNK_RE = re.compile(
    r"hiring event|hiring (all|multiple|now)|immediate (start|hire|"
    r"openings?)|urgently? hiring|mass hiring|walk-?in|multiple (openings|"
    r"positions)|we ?are hiring|join our (team|talent)|staffing (agency|"
    r"firm)|recruiting (event|fair)|apply now", re.I)


# ---------------------------------------------------------------- score

def score_job(job, cfg: dict, resume_kws: List[str]) -> Optional[Tuple[float, str]]:
    """Returns (score, human-readable breakdown) or None if not scoreable.
    Same contract as the old per-site score_job."""
    title = (job["title"] or "")
    desc = (job["description"] or "")
    jd = f"{title.lower()} {desc.lower()}"
    if len(desc) < 80:
        return None
    sg = ""
    if isinstance(job, dict):
        sg = str(job.get("search_group") or "")
    elif hasattr(job, "keys") and "search_group" in job.keys():
        sg = str(job["search_group"] or "")
    _tname, track = resolve_track(cfg, title=title, search_group=sg)

    components = [
        skills_points(jd, cfg, track=track),
        title_points(cfg, title),
        resume_points(jd, resume_kws),
        recency_points(job["posted"] or ""),
    ]
    total = sum(pts for pts, _ in components)
    parts = [p for _, p in components]
    if JUNK_RE.search(title):
        total -= 10
        parts.append("junk title -10")
    total = round(max(0.0, min(100.0, total)), 1)
    return total, "; ".join(parts)


# ---------------------------------------------------------------- dedupe

def dedupe_key(title: str, company: str) -> str:
    """Normalized fingerprint: same posting found by three searches (or
    reposted under a new id) collapses to one key. Seniority filler and
    numbering are dropped so 'Help Desk Technician I' == 'Help Desk
    Technician'."""
    def norm(text):
        toks = [_fold(t) for t in
                re.findall(r"[a-z][a-z\d]*", (text or "").lower())]
        return " ".join(t for t in toks if t not in _TITLE_FILLER)
    return f"{norm(title)}|{norm(company)}"


def dedupe_queue(candidates: List[dict], existing: List[dict]) -> Tuple[List[dict], List[Tuple[dict, str]]]:
    """candidates: job rows ordered best-first. existing: already-queued
    rows. Returns (keep, [(job, kept_job_id), ...]) -- later duplicates
    of a key are dropped."""
    seen = {dedupe_key(r["title"], r["company"]): r["job_id"]
            for r in existing}
    keep, dupes = [], []
    for job in candidates:
        key = dedupe_key(job["title"], job["company"])
        if key in seen:
            dupes.append((job, seen[key]))
        else:
            keep.append(job)
            seen[key] = job["job_id"]
    return keep, dupes
