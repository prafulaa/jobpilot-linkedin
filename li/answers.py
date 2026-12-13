"""Answer bank for LinkedIn application questions: fuzzy-match form questions to answers.yaml."""
from pathlib import Path
from core.answers import (
    OPTION_THRESHOLD,
    QUESTION_THRESHOLD,
    _clean,
    _key_tokens,
    best_option,
    load_answers as _core_load_answers,
    load_answers_layered as _core_load_answers_layered,
    match_question,
    truthy,
)

ROOT = Path(__file__).resolve().parent.parent
ANSWERS_PATH = ROOT / "answers.yaml"
SHARED_ANSWERS_PATH = ROOT / "answers_shared.yaml"
_DEFAULT_ANSWERS_PATH = ANSWERS_PATH


def load_answers(path: Path | None = None):
    if path is None:
        path = ANSWERS_PATH
    if Path(path).resolve() == _DEFAULT_ANSWERS_PATH.resolve():
        return _core_load_answers_layered(path, SHARED_ANSWERS_PATH)
    return _core_load_answers(path)


__all__ = [
    "ROOT",
    "ANSWERS_PATH",
    "QUESTION_THRESHOLD",
    "OPTION_THRESHOLD",
    "load_answers",
    "_clean",
    "_key_tokens",
    "match_question",
    "best_option",
    "truthy",
]
