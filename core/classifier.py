"""Question classifier: ordered keyword rules resolving paraphrase
families to answers, as a second chance after the fuzzy answer bank.
Values mirror the user's bank/profile (2 years experience, authorized,
no sponsorship needed, Bachelor's completed). Skill-specific years are
answered only for skills present in the resume/config skill map --
anything else returns None (park, never guess).
"""
import re
from typing import List, Optional

# Baseline skills the user has attested experience with
DEFAULT_KNOWN_SKILLS = [
    "python", "sql", "mysql", "database", "relational database",
    "javascript", "typescript", "next.js", "nextjs", "react",
    "html", "css", "rest", "api", "windows", "linux", "git",
    "github", "excel", "power bi", "tableau",
]

DECLINE = "__DECLINE__"   # signal: pick the decline/not-answer option

# Voluntary self-ID questions (EEO). Deliberately narrow: "As a federal
# contractor it is a BFOQ that all employees are U.S. citizens" is a
# citizenship question, not self-ID, and must keep its banked answer.
EEO_RE = re.compile(
    r"hispanic or latino|\brace\b|ethnicit|gender|\bsex\b|sexual "
    r"orientation|transgender|non-?binary|pronoun|veteran|disabilit|"
    r"nationality|national origin|why are you being asked|cc-?305|"
    r"omb control|readjustment assistance|self-?identif|protected "
    r"class|over (?:the age of )?40\b|\breligio|identify yourself", re.I)


def _skill_in(text: str, skills: List[str]) -> Optional[str]:
    low = text.lower()
    for s in skills:
        if s in low:
            return s
    return None


def _skill_clause(low: str) -> str:
    """Text naming the skill the question is about, after 'with/in/using'
    or 'years of'. 'years of experience' (no specific skill) yields ''
    so it is treated as the total-years question."""
    for sep in (" with ", " in ", " using ", " years of "):
        if sep in low:
            clause = low.split(sep, 1)[1].strip()
            if clause.startswith("experience"):
                return ""    # total-years phrasing
            return clause
    return ""


def _is_total_years(q: str) -> bool:
    return "years" in q.lower() and _skill_clause(q.lower()) == ""


def classify(
    question: str,
    known_skills: Optional[List[str]] = None,
    platform: str = "LinkedIn"
) -> Optional[str]:
    q = question.lower().strip().rstrip("*").strip()
    if not q:
        return None

    skills = known_skills if known_skills is not None else DEFAULT_KNOWN_SKILLS

    # --- EEO / demographic -> decline ---
    if re.search(r"hispanic or latino|race\b|ethnicit|gender|sexual "
                 r"orientation|veteran|disabilit|why are you being asked",
                 q):
        return DECLINE

    # --- sponsorship family (order matters: before authorization) ---
    if "sponsor" in q or "h-1b" in q or "h1b" in q:
        return "Yes" if "without" in q else "No"
    if re.search(r"transfer or continue an existing|need your next "
                 r"employer to sponsor", q):
        return "No"

    # --- work authorization / citizenship ---
    if re.search(r"legally authorized|authorized to work|right to work|"
                 r"eligible to work", q):
        return "Yes"
    if re.search(r"citizenship|citizen\b|permanent resident", q):
        return "U.S. Citizen/Permanent Resident"
    if re.search(r"work on a w2|w-2\b", q):
        return "Yes"

    # --- clearance / background / drug ---
    if re.search(r"security clearance|top secret|ts/sci|polygraph", q):
        return "No"
    if "background check" in q or "drug test" in q:
        return "Yes"

    # --- experience ---
    if re.search(r"how many years", q) or re.search(r"years of\b.*"
                                                     r"experience", q):
        clause = _skill_clause(q)
        if clause == "" or _skill_in(clause, skills):
            return "2"   # total, or a skill the user attested
        return None      # unknown skill years -> park
    if re.search(r"do you have (hands-on )?(experience|working "
                 r"experience)", q) or re.search(r"experience (working|"
                                                 r"with) ", q):
        return "Yes" if _skill_in(q, skills) else None
    if re.search(r"rate your .*(scale|out of)|on a scale of", q):
        return "3" if _skill_in(q, skills) else None
    if re.search(r"have you built|built and deployed|portfolio", q):
        return "Yes"

    # --- education ---
    if re.search(r"completed the following level of education|highest "
                 r"level of education|degree\??$", q):
        if "associate" in q:
            return "Yes"
        if "bachelor" in q or "highest" in q:
            return "Bachelor's Degree" if "highest" in q else "Yes"
        if "master" in q or "phd" in q or "doctor" in q:
            return "No"

    # --- work arrangement ---
    if re.search(r"hybrid|on-?site|office setting|remotely|remote\b", q) \
            and re.search(r"comfortable|willing|open to|work", q):
        return "Yes"
    if re.search(r"relocat", q):
        return "Yes"
    if re.search(r"travel", q):
        return "Yes"

    # --- availability / money / misc ---
    if re.search(r"notice period|when can you start|earliest start", q):
        return "Immediately"
    if re.search(r"salary|compensation|ctc|pay range|expected", q):
        return "Open to discussion"
    if re.search(r"how did you hear|how did you find|come across", q):
        return platform
    if re.search(r"18 years|age of majority|legal age", q):
        return "Yes"
    if re.search(r"proficiency in english|english proficiency|"
                 r"level of english", q):
        return "Professional"
    if re.search(r"live coding|assessment|coding (challenge|session)s?",
                 q) and re.search(r"open to|willing|complete", q):
        return "Yes"
    if re.search(r"authorized to perform|eligible to work in the "
                 r"united states", q):
        return "Yes"
    if re.search(r"do you have a valid driver s license|driver's license", q):
        return "Yes"

    return None


def is_decline(answer: str) -> bool:
    return answer == DECLINE


def classify_form_answer(question: str, platform: str = "LinkedIn") -> Optional[str]:
    """Only infer answers established by the application context."""
    q = question.lower()
    if re.search(r"how did you hear|how did you find|come across", q):
        return platform
    if EEO_RE.search(q):
        return DECLINE
    return None
