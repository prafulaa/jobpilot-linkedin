"""Shared grounded evidence matcher across job boards.

Matches verified accomplishments from ``cover_letter.evidence_examples``
only when BOTH the posting mentions the trigger terms AND the selected
resume actually contains ``resume_phrase`` (never fabricating claims).
"""
from functools import lru_cache
from pathlib import Path
from typing import Callable, Optional

from core.resume_variants import resolve_resume_path
from core.scoring import term_pattern


@lru_cache(maxsize=16)
def _cached_doc_text(path_str: str, mtime_ns: int, size: int,
                     parser: Callable[[Path], str]) -> str:
    return " ".join((parser(Path(path_str)) or "").lower().split())


def best_evidence_example(job: dict, cfg: dict,
                          parser: Optional[Callable[[Path], str]] = None) -> str:
    """Return the highest-overlap verified evidence sentence for ``job``,
    or ``""`` when none of the configured resume-backed examples apply."""
    examples = (cfg.get("cover_letter") or {}).get("evidence_examples") or []
    if not examples:
        return ""
    if parser is None:
        from hs.triage import _parse_resume as parser
    path = resolve_resume_path(job or {}, cfg)
    if path is None:
        return ""
    try:
        st = path.stat()
        resume = _cached_doc_text(str(path), st.st_mtime_ns, st.st_size, parser)
    except (OSError, AttributeError):
        return ""
    posting = f"{(job or {}).get('title') or ''} {(job or {}).get('description') or ''}"
    ranked = sorted(
        examples,
        key=lambda e: -sum(bool(term_pattern(t).search(posting))
                           for t in (e.get("terms") or ())),
    )
    for ex in ranked:
        phrase = str(ex.get("resume_phrase") or "").lower().strip()
        terms = ex.get("terms") or ()
        sentence = str(ex.get("sentence") or "").strip()
        if phrase and sentence and phrase in resume \
                and any(term_pattern(t).search(posting) for t in terms):
            return sentence
    return ""
