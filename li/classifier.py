"""Question classifier for LinkedIn applications."""
from core.classifier import (
    DECLINE,
    DEFAULT_KNOWN_SKILLS as _KNOWN_SKILLS,
    _is_total_years,
    _skill_clause,
    classify as _core_classify,
    is_decline,
)


def _skill_in(text: str) -> str | None:
    from core.classifier import _skill_in as _core_si
    return _core_si(text, _KNOWN_SKILLS)


def classify(question: str, known_skills=None) -> str | None:
    return _core_classify(question, known_skills=known_skills, platform="LinkedIn")


__all__ = [
    "_KNOWN_SKILLS",
    "DECLINE",
    "_skill_in",
    "_skill_clause",
    "_is_total_years",
    "classify",
    "is_decline",
]
