"""Explain early-career matches using evidence in the selected resume."""
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import re

from core.scoring import best_title_family, resolve_track, resume_keywords, score_job, term_in
from core.resume_variants import resume_text_for_group


# Include common demands absent from a resume so coverage has a denominator.
TECHNOLOGIES = (
    "windows|microsoft 365|sharepoint|power automate|powershell|hardware|broadcast|"
    "video signal|editing bays|workstations|backups|permissions|servers|"
    "network connectivity|active directory|entra id|intune|servicenow|jamf|"
    "linux|ubuntu|nginx|python|java|c++|javascript|typescript|sql|postgresql|"
    "mysql|react|next.js|node.js|git|github actions|docker|rest api|"
    "aws|azure|gcp|kubernetes|terraform|ansible|salesforce|splunk|"
    "selenium|playwright|jira|vmware|ccna|security+|dns|dhcp|sccm|"
    "troubleshooting|technical support|video|networking|equipment|installation|"
    "power apps|power bi|okta|ticketing|macos|av equipment"
).split("|")
SYNONYMS = {
    "microsoft 365": ("office 365", "m365", "o365"),
    "active directory": ("AD DS",), "entra id": ("azure ad",),
    "rest api": ("restful api", "rest apis"), "aws": ("amazon web services",),
    "permissions": ("access permissions",), "backups": ("backup",),
    "workstations": ("workstation",), "servers": ("server",),
    "troubleshooting": ("troubleshoot", "diagnose", "troubleshoots"),
    "networking": ("network connectivity", "computer networking"),
    "av equipment": ("audiovisual equipment", "audio visual equipment", "broadcast equipment"),
}
SECTIONS = {"summary": 1, "technical skills": 1, "skills": 1, "education": 2,
            "projects": 3, "experience": 4, "professional experience": 4,
            "work experience": 4, "additional experience": 2, "volunteer experience": 2}
LEVEL = re.compile(r"\b(senior|sr\.?|lead|principal|staff engineer|director|manager|supervisor|architect|III|IV)\b", re.I)
NUMBERS = "zero one two three four five six seven eight nine ten".split()
YEARS = re.compile(r"\b(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)"
                   r"(?:\s*[-‐‑–—]\s*\d{1,2})?\+?\s*(?:years?|yrs?)\b"
                   r"(?:\s+of)?(?:\s+[\w/+,()-]+){0,12}?\s+experience\b", re.I)
# Company marketing copy ("we bring 30 years of experience to ...") is not
# a requirement -- don't flag it, however it is phrased. A real posting
# for these families never demands more than 15 years either.
MARKETING_YEARS = re.compile(
    r"\b(?:we|our|us|ourselves|founded|family.owned|serving|combined|"
    r"in business|proud(?:ly)?|industry leading)\b", re.I)
MAX_PLAUSIBLE_YEARS = 15

# Hard cap ONLY when the posting demands a clearance already in hand.
# "Active" stays within clearance-level vocabulary ("active Top Secret/SCI
# clearance"), so veterans copy ("active duty service members and
# clearance-bearing professionals") can't collocate its way into a flag.
# Obtainable wording (ability to obtain, clearance eligible, ...) and
# preferred/a-plus mentions get the soft eligibility flag instead.
_CLEARANCE_WORDS = (r"top|secret(?:/sci)?|ts/?sci|security|"
                    r"government(?:[- ]issued)?|dod|federal|u\.s\.|us|"
                    r"full[- ]scope|poly(?:graph)?|ci|fsi|interim|"
                    r"equivalent|higher|level|range")
CLEARANCE_HARD = re.compile(
    rf"active(?:\s+(?:{_CLEARANCE_WORDS}))*\s+(?:security\s+)?clearance"
    r"|active\s+(?:[\w-]+\s+)?TS/?SCI"
    r"|current.{0,25}TS/SCI|clearance required"
    r"|must already (?:hold|possess).{0,35}(?:clearance|TS/SCI)|"
    r"must (?:hold|possess|have).{0,35}(?:clearance|TS/SCI)", re.I)
CLEARANCE_OBTAINABLE = re.compile(r"obtain|(?:can|willing|able) to acquire|eligible", re.I)
_PREFERRED_CLAUSE = re.compile(r"preferred|nice.to.have|bonus|desirabl|a plus", re.I)

# State (or state-equivalent) a posting location resolves to; "" when the
# location is remote / US-wide / unreadable rather than clearly elsewhere.
_STATE_NAMES = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar",
    "california": "ca", "colorado": "co", "connecticut": "ct",
    "delaware": "de", "district of columbia": "dc", "florida": "fl",
    "georgia": "ga", "hawaii": "hi", "idaho": "id", "illinois": "il",
    "indiana": "in", "iowa": "ia", "kansas": "ks", "kentucky": "ky",
    "louisiana": "la", "maine": "me", "maryland": "md",
    "massachusetts": "ma", "michigan": "mi", "minnesota": "mn",
    "mississippi": "ms", "missouri": "mo", "montana": "mt",
    "nebraska": "ne", "nevada": "nv", "new hampshire": "nh",
    "new jersey": "nj", "new mexico": "nm", "new york": "ny",
    "north carolina": "nc", "north dakota": "nd", "ohio": "oh",
    "oklahoma": "ok", "oregon": "or", "pennsylvania": "pa",
    "rhode island": "ri", "south carolina": "sc", "south dakota": "sd",
    "tennessee": "tn", "texas": "tx", "utah": "ut", "vermont": "vt",
    "virginia": "va", "washington": "wa", "west virginia": "wv",
    "wisconsin": "wi", "wyoming": "wy", "puerto rico": "pr",
    "washington dc": "dc",
}
_STATE_CODES = "al ak az ar ca co ct de fl ga hi id il in ia ks ky la " \
               "me md ma mi mn ms mo mt ne nv nh nj nm ny nc nd oh ok or " \
               "pa ri sc sd tn tx ut vt va wa wv wi wy pr"
_STATE_CODE_SET = set(_STATE_CODES.split())
# state codes that are also English words: only trust them at the end of
# the location or right before a ZIP, never mid-phrase ("work in ...")
_WORDY_CODES = {"hi", "in", "me", "ok", "or"}
_USA_WIDE = re.compile(r"\b(?:remote|united states|usa|nationwide|"
                       r"anywhere)\b", re.I)


_DC_DOTS = re.compile(r"(?<![a-z0-9])d\.?\s*c\.?(?![a-z0-9])", re.I)


def _norm_location(location: str) -> str:
    low = _DC_DOTS.sub("dc", (location or "").casefold())
    return re.sub(r"[^\w]+", " ", low).strip()


def _years_value(match) -> int:
    value = match[1].lower()
    return int(value) if value.isdigit() else NUMBERS.index(value)


def area_state(location: str) -> str:
    """Two-letter state code a job location sits in ("" = not clear).
    Indeed locations carry prefixes/suffixes ("90 min · Owings Mills,
    MD", "Hybrid work in Denver, CO 80014"), so codes are matched as
    standalone tokens anywhere, not only at the end. A named place beats
    a "remote" keyword: "Hybrid remote in Denver, CO" is a Denver job."""
    low = _norm_location(location)
    if not low:
        return ""
    tokens = low.split()
    # multiword names first: "west virginia" must not read as virginia,
    # "washington dc" must not read as washington state
    for name in ("district of columbia", "west virginia", "new hampshire",
                 "new jersey", "new mexico", "new york", "north carolina",
                 "north dakota", "rhode island", "south carolina",
                 "south dakota", "puerto rico", "washington dc"):
        if re.search(rf"\b{name}\b", low):
            return _STATE_NAMES[name]
    for t in tokens:
        if t in _STATE_NAMES:
            return _STATE_NAMES[t]
    # two-letter codes: "in"/"or"/"hi"... are English words, so accept
    # them only at the end, right before a ZIP, or comma-adjacent as in
    # Indeed's "City, OR (Area name)" format
    for i, t in enumerate(tokens):
        if t in _WORDY_CODES and not (
                i == len(tokens) - 1
                or (i + 1 < len(tokens) and tokens[i + 1].isdigit())
                or re.search(rf",\s*{t}\b", location or "", re.I)):
            continue
        if t in _STATE_CODE_SET:
            return t
    return ""


def location_gate(cfg: dict, location: str, title: str):
    """(local, remote, outside) for a job's location/title. Shared by the
    scorer and by Indeed's card pre-filter: `outside` jobs can never earn
    a queue slot, so search skips their detail fetch entirely -- one
    fewer page load for Cloudflare to judge."""
    priorities = cfg["search"].get("priority_locations") or []
    allowed = {str(r).casefold() for r in
               cfg["search"].get("allowed_regions") or [] if str(r).strip()}
    if not (priorities or allowed):
        return False, False, False
    low = (location or "").casefold()
    # Match full configured place names, including state for ambiguous
    # cities. Normalize D.C. -> dc so "Washington, D.C." matches "Washington DC".
    normalized = " " + _norm_location(location) + " "
    for full, short in ((" virginia ", " va "), (" maryland ", " md "),
                        (" district of columbia ", " dc ")):
        normalized = normalized.replace(full, short)
    local = any(" " + _norm_location(place) + " "
                in normalized
                for place in priorities
                if isinstance(place, str) and place.strip())
    # "Hybrid remote in Denver, CO" still wants Denver locals: count it
    # as on-site for gating, not as a remote free pass
    on_site = bool(re.search(r"\bhybrid\b|\bon.?site\b", low))
    remote = (bool(re.search(r"\bremote\b", low + " " + title.casefold()))
              or bool(_USA_WIDE.search(low))) and not on_site
    state = area_state(location or "")
    outside = bool(allowed and state and state not in allowed
                   and not local and not remote)
    return local, remote, outside


def mentions(term, text):
    if term == "react":
        return bool(re.search(r"\bReact(?:\.?js| Native)?\b(?!\s+to\b)", text, re.I))
    if term == "windows":
        return bool(re.search(r"\bWindows\b", text) or
                    re.search(r"\bwindows (?:server|desktop|10|11|os)\b", text, re.I))
    return any(term_in(name, text) for name in (term, *SYNONYMS.get(term, ())))


@lru_cache(maxsize=16)
def resume_evidence(text, skills):
    """Preserve bullet continuations and the strongest source for each skill."""
    sections, section, buffer = [], "summary", ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        heading = line.rstrip(":").casefold()
        if heading in SECTIONS or line[:1] in "•●▪" or line.startswith("- ") or buffer.endswith("."):
            if buffer:
                sections.append((section, buffer))
            buffer = ""
        if heading in SECTIONS:
            section = heading
        else:
            buffer = (buffer + " " + line.lstrip("•●▪ ")).strip()
    if buffer:
        sections.append((section, buffer))
    evidence = {}
    for section, line in sorted(sections, key=lambda row: -SECTIONS[row[0]]):
        for skill in skills:
            if skill not in evidence and mentions(skill, line):
                evidence[skill] = (section, line)
    return evidence


def _demands_clearance(text):
    """True when a sentence states the job needs a clearance already in
    hand. Same section tracking as the years scan: clearance mentions in
    preferred / nice-to-have / bonus / a-plus sentences are soft, and a
    sentence offering an obtainable clearance never caps the score."""
    preferred = False
    for sentence in re.split(r"[\n;.!?]", text):
        if re.fullmatch(r"\s*(?:preferred qualifications|nice.to.haves?)\s*:?", sentence, re.I):
            preferred = True
        if re.fullmatch(r"\s*(?:basic|required|minimum) qualifications\s*:?", sentence, re.I):
            preferred = False
        if preferred or _PREFERRED_CLAUSE.search(sentence):
            continue
        if CLEARANCE_HARD.search(sentence) and not CLEARANCE_OBTAINABLE.search(sentence):
            return True
    return False


def _qualifications(title, description, max_years):
    """(flags, years_over_target). flags excludes the years demand -- it is
    a soft signal (penalized, not gating), while clearance/seniority cap
    the score outright."""
    flags = []
    if LEVEL.search(title):
        flags.append("Senior or leadership title")
    if re.search(r"expression of interest|talent community|future opportunities", title, re.I):
        flags.append("Future consideration")
    if re.search(r"skillbridge", title, re.I):
        flags.append("Check SkillBridge eligibility")
    if _demands_clearance(title + "\n" + description):
        flags.append("Confirm existing clearance")
    elif re.search(r"must be (?:a |an )?(?:U\.?S\.? person|United States Citizen|U\.?S\.? citizen)|"
                   r"(?:obtain|acquire|eligible for).{0,35}(?:clearance|public trust)|"
                   r"clearance.eligib|clearance or ability to obtain", description, re.I):
        flags.append("Confirm employer eligibility requirement")
    years_over, years_noted = 0, False
    preferred = False
    for sentence in re.split(r"[\n;.!?]", description):
        if re.fullmatch(r"\s*(?:preferred qualifications|nice.to.haves?)\s*:?", sentence, re.I):
            preferred = True
        if re.fullmatch(r"\s*(?:basic|required|minimum) qualifications\s*:?", sentence, re.I):
            preferred = False
        if preferred or re.search(r"preferred|nice.to.have|bonus|desirabl", sentence, re.I):
            continue
        match = YEARS.search(sentence)
        if match:
            if MARKETING_YEARS.search(sentence) \
                    or _years_value(match) > MAX_PLAUSIBLE_YEARS:
                continue
            minimum = _years_value(match)
            if minimum > max_years:
                years_over = max(years_over, minimum - max_years)
                if not years_noted:
                    flags.append(f"Experience to verify: {match[0]}")
                    years_noted = True
    return flags, years_over


def qualification_flags(title, description, max_years):
    return _qualifications(title, description, max_years)[0]


@dataclass
class Fit:
    score: float
    family: str
    matched: list
    gaps: list
    flags: list
    evidence: str
    location_note: str

    def explain(self):
        facts = [self.family, "Resume supports " + (", ".join(self.matched) or "no identified skills")]
        if self.evidence:
            facts.append(self.evidence)
        if self.gaps:
            facts.append("Also mentioned, absent from resume: " + ", ".join(self.gaps))
        return " | ".join(facts + self.flags + ([self.location_note] if self.location_note else []))


def assess(job, cfg, resume):
    title, desc = job["title"] or "", job["description"] or ""
    settings = cfg["scoring"]
    sg = ""
    if isinstance(job, dict):
        sg = str(job.get("search_group") or "")
    elif hasattr(job, "keys") and "search_group" in job.keys():
        sg = str(job["search_group"] or "")
    _tname, track = resolve_track(cfg, title=title, search_group=sg)
    track_skills = []
    if isinstance((track or {}).get("skills"), dict):
        track_skills = list(track["skills"].keys())
    elif isinstance((track or {}).get("skills"), list):
        track_skills = list(track["skills"])
    track_skill_set = {str(s).strip().lower() for s in track_skills}
    skills = tuple(dict.fromkeys([*track_skills, *settings.get("skills", []), *TECHNOLOGIES]))
    evidence = resume_evidence(resume, skills)
    demands = [s for s in skills if mentions(s, title+" "+desc)]
    matched = sorted(
        (s for s in demands if s in evidence),
        key=lambda s: (-(1 if s.lower() in track_skill_set else 0), -SECTIONS[evidence[s][0]]),
    )
    gaps = [s for s in demands if s not in evidence]
    best, family = best_title_family(cfg["search"]["keyword_groups"], title)
    # One broad shared word is weak evidence. Reward concrete duties and coverage.
    title_score = {0:0, 3:8, 8:25, 15:35}[best]
    coverage = len(matched) / max(1, len(demands))
    depth = sum(SECTIONS[evidence[s][0]] for s in matched[:4])
    score = title_score + 30*coverage + min(25, depth*2) + min(10, 2*len(matched))
    flags, years_over = _qualifications(title, desc,
                                        settings.get("target_experience_years", 2))
    if years_over:
        # a years demand the resume can't yet meet trims the score, it
        # does not disqualify -- postings routinely ask above what they
        # will actually accept for early-career hires
        score -= min(15, 4 * years_over)
        score = max(0.0, score)
    location_note = ""
    if (cfg["search"].get("priority_locations")
            or cfg["search"].get("allowed_regions")) and "location" in job.keys():
        local, remote, outside = location_gate(
            cfg, job["location"] or "", title)
        allowed = {str(r).casefold() for r in
                   cfg["search"].get("allowed_regions") or [] if str(r).strip()}
        score = .90*score + (10 if local else 8 if remote else 0)
        location_note = ("Priority location" if local else "Remote listed; confirm residency" if remote
                         else "Check location or relocation")
        if outside:
            # clearly outside the configured search region: can never be
            # worth a queue slot, whatever the skills say
            threshold = float(settings.get("threshold", 45))
            score = min(score, threshold - 6)
            location_note = (f"Outside {'/'.join(sorted(allowed)).upper()} "
                             f"search area ({(job['location'] or '')[:40]})")
    zone = cfg.get("profile", {}).get("search_time_zone")
    zones = re.search(r"(Pacific/Mountain|Eastern/Central) Time", title, re.I)
    if zones and zone and zone.casefold() not in zones[1].casefold().split("/"):
        flags.append("Check required time zone against search region")
    graduation = re.search(r"Expected\s+\w+\s+(20\d{2})", resume, re.I)
    cohort = re.search(r"\b(20\d{2}) graduates\b", title, re.I)
    if graduation and cohort and graduation[1] != cohort[1] and graduation[1] not in title:
        flags.append("Check employer graduation window")
    # Hard gates only: nothing the resume supports, a senior/leadership
    # title, or an existing-clearance demand cap the score. Soft flags
    # (years to verify, eligibility, timezone...) ride along in the
    # explanation instead of burying jobs the resume otherwise matches.
    hard = (not matched
            or any(f.startswith(("Senior or leadership title",
                                "Confirm existing clearance")) for f in flags))
    if hard:
        score = min(score, 39)
    quote = ""
    if matched:
        section, line = evidence[matched[0]]
        quote = f"{section.capitalize()}: {line}"
    return Fit(round(score, 1), family, matched, gaps, flags, quote, location_note)


def scorer_for(cfg, default_text, loader):
    @lru_cache(maxsize=16)
    def keywords(text):
        return resume_keywords(text)

    settings = json.dumps([cfg["scoring"], cfg["search"].get("keyword_groups", {}),
                           cfg["search"].get("priority_locations", []),
                           cfg["search"].get("experience_levels", []),
                           cfg["search"].get("allowed_regions", []),
                           cfg.get("profile", {}).get("search_time_zone")], sort_keys=True)

    @lru_cache(maxsize=16)
    def prefix(text):
        digest = hashlib.sha256(("fit-v4\n"+settings+"\n"+text).encode()).hexdigest()[:16]
        return f"Resume fit | {digest} | "

    def document(job):
        return resume_text_for_group(job["search_group"] or "", cfg, default_text, loader)

    def outdated(job):
        return not (job["score_detail"] or "").startswith(prefix(document(job)))

    def score(job):
        text = document(job)
        if cfg["scoring"].get("resume_evidence"):
            if not text.strip() or len(job["description"] or "") < 80:
                return None
            fit = assess(job, cfg, text)
            return fit.score, prefix(text) + fit.explain()
        return score_job(job, cfg, keywords(text))
    return score, outdated


def triage_inputs(conn, cfg, default_text, loader, storage):
    score, outdated = scorer_for(cfg, default_text, loader)
    jobs = storage.get_scoreable(conn)
    if cfg["scoring"].get("resume_evidence") and default_text:
        jobs.extend(row for row in storage.get_jobs(conn, "queued")
                    if len(row["description"] or "") >= 80 and outdated(row))
        previous = conn.execute(
            "SELECT * FROM jobs WHERE status='skipped' AND "
            "score_detail LIKE 'Resume fit |%' AND (error LIKE "
            "'score % below threshold %' OR error LIKE 'above experience "
            "level%' OR error LIKE 'duplicate posting%')")
        jobs.extend(row for row in previous if outdated(row))
        manual = []
        for row in storage.get_jobs(conn, "manual"):
            if len(row["description"] or "") >= 80 and outdated(row):
                result = score(row)
                if result is None:   # empty variant resume text -- skip,
                    continue         # don't abort the whole triage pass
                value, detail = result
                manual.append((value, detail, row["job_id"]))
        with conn:
            conn.executemany("UPDATE jobs SET score=?,score_detail=? WHERE job_id=? AND status='manual'", manual)
    return score, jobs
