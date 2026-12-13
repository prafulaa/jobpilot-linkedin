"""One config loader for every entry point.

Both configs (config.yaml / config_hs.yaml) were read ad hoc with
yaml.safe_load at ~10 call sites -- no defaults merge, no validation.
This module gives every caller the same contract:

    cfg = core.config.load(path)   # plain dict, missing keys filled in

Validation is deliberately NON-FATAL: a bad value is coerced where that
is unambiguous, and a warning is returned (surfaced by the dashboards
and `python main.py doctor`) instead of taking a working bot down.
"""
from copy import deepcopy
from pathlib import Path
from threading import Lock, local
from typing import List, Optional

import yaml

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS = {
    "apply": {"workers": 1},
    "automation": {"enabled": False, "run_hour": 9, "marathon": False},
    "browser": {"profile_dir": "", "use_real_chrome": False},
    "safety": {
        "daily_cap": 15,
        "delay_min_seconds": 15,
        "delay_max_seconds": 45,
        "first_run_dry_run": True,
    },
    "scoring": {"skills": [], "threshold": 45},
    "tracks": {},
    "search": {
        "company_blacklist": [], "title_blacklist": [],
        "keyword_groups": {}, "max_pages_per_search": 2,
        "locations": [],
    },
    "notify": {"toast": True},
    "profile": {},
    # facts the form engine may answer from (see core/resolver.py);
    # profile_base.yaml supplies them, a site config may override
    "facts": {},
}

_diagnostics = local()
_YAML_CACHE_LOCK = Lock()
_YAML_CACHE: dict[Path, tuple[int, int, object]] = {}


def _read_yaml_cached(path: Path):
    """Parse YAML only when mtime_ns/size changes; avoids re-parsing on API polls."""
    key = path.resolve()
    st = key.stat()
    with _YAML_CACHE_LOCK:
        hit = _YAML_CACHE.get(key)
        if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            return deepcopy(hit[2])
    with open(path, encoding="utf-8") as f:
        parsed = yaml.safe_load(f) or {}
    with _YAML_CACHE_LOCK:
        if len(_YAML_CACHE) >= 16:
            _YAML_CACHE.clear()
        _YAML_CACHE[key] = (st.st_mtime_ns, st.st_size, deepcopy(parsed))
    return parsed


def load(path: Optional[Path] = None) -> dict:
    """Safe-load a config with defaults merged under every known section
    (user values always win). Never raises on malformed YAML -- returns
    defaults with a warning."""
    _diagnostics.warnings = []
    path = Path(path) if path else ROOT / "config.yaml"
    try:
        cfg = _read_yaml_cached(path)
    except FileNotFoundError:
        _warn(f"{path.name}: not found -- using defaults")
        cfg = {}
    except Exception as e:
        _warn(f"{path.name}: unreadable ({e}) -- using defaults")
        cfg = {}
    if not isinstance(cfg, dict):
        _warn(f"{path.name}: expected a mapping at top level")
        cfg = {}
    base_cfg = {}
    base_path = path.parent / "profile_base.yaml"
    if path.name != "profile_base.yaml" and base_path.is_file():
        try:
            loaded_base = _read_yaml_cached(base_path)
            if isinstance(loaded_base, dict):
                base_cfg = loaded_base
            else:
                _warn("profile_base.yaml: expected a mapping at top level")
        except Exception as e:
            _warn(f"profile_base.yaml: unreadable ({e})")
    merged = _deep_merge(_deep_merge(DEFAULTS, base_cfg), cfg)
    _validate(merged)
    return merged


def last_warnings() -> List[str]:
    """Warnings from the most recent load() (empty list = clean)."""
    return list(getattr(_diagnostics, "warnings", []))


def _warn(msg: str):
    if not hasattr(_diagnostics, "warnings"):
        _diagnostics.warnings = []
    _diagnostics.warnings.append(msg)


def _deep_merge(base: dict, over: dict) -> dict:
    out = deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _as_int(section: dict, key: str, lo: int, hi: int,
            where: str) -> Optional[int]:
    v = section.get(key)
    if v is None:
        return None
    if isinstance(v, bool):   # int(True) == 1: a bool is never a number
        _warn(f"{where}.{key}: expected a number, got a boolean ({v!r})")
        return None
    try:
        iv = int(v)
    except (TypeError, ValueError, OverflowError):
        _warn(f"{where}.{key}: not a number ({v!r})")
        return None
    if iv < lo or iv > hi:
        _warn(f"{where}.{key}: {iv} outside {lo}..{hi}")
        return max(lo, min(hi, iv))
    return iv


def _validate(cfg: dict) -> List[str]:
    """Coerce + sanity-check the knobs the bot actually depends on.
    Returns warning strings; fixes are applied in place where safe."""
    for name in ("safety", "apply", "automation", "scoring", "search", "browser", "profile"):
        if name in cfg and not isinstance(cfg[name], dict):
            _warn(f"{name}: expected a mapping -- using defaults")
            cfg[name] = deepcopy(DEFAULTS.get(name, {}))
    s = cfg.get("safety") or {}
    if not isinstance(s.get("first_run_dry_run"), bool):
        _warn("safety.first_run_dry_run: expected a boolean -- using dry run")
        s["first_run_dry_run"] = True
    cap = _as_int(s, "daily_cap", 1, 200, "safety")
    s["daily_cap"] = cap if cap is not None else DEFAULTS["safety"]["daily_cap"]
    lo = _as_int(s, "delay_min_seconds", 0, 3600, "safety")
    hi = _as_int(s, "delay_max_seconds", 0, 7200, "safety")
    s["delay_min_seconds"] = lo if lo is not None else DEFAULTS["safety"]["delay_min_seconds"]
    s["delay_max_seconds"] = hi if hi is not None else DEFAULTS["safety"]["delay_max_seconds"]
    lo, hi = s["delay_min_seconds"], s["delay_max_seconds"]
    if lo is not None and hi is not None and lo > hi:
        s["delay_min_seconds"], s["delay_max_seconds"] = hi, lo
        _warn("safety: delay_min > delay_max -- swapped")

    a = cfg.get("apply") or {}
    w = _as_int(a, "workers", 1, 5, "apply")
    a["workers"] = w if w is not None else DEFAULTS["apply"]["workers"]

    au = cfg.get("automation") or {}
    h = _as_int(au, "run_hour", 0, 23, "automation")
    au["run_hour"] = h if h is not None else DEFAULTS["automation"]["run_hour"]

    sc = cfg.get("scoring") or {}
    if "target_experience_years" in sc:
        years = _as_int(sc, "target_experience_years", 0, 50, "scoring")
        sc["target_experience_years"] = 2 if years is None else years
    t = sc.get("threshold")
    # exclude bool: isinstance(True, int) is True in Python
    if isinstance(t, bool) or not isinstance(t, (int, float)) \
            or not (0 <= t <= 100):
        _warn(f"scoring.threshold: expected 0-100, got {t!r}")
        sc["threshold"] = DEFAULTS["scoring"]["threshold"]

    w = sc.get("skill_weights")
    if w is not None:
        if not isinstance(w, dict):
            _warn("scoring.skill_weights: expected a mapping "
                  f"skill -> weight, got {type(w).__name__}; ignored")
            sc["skill_weights"] = {}
        else:
            clean = {}
            for k, v in w.items():
                if isinstance(v, bool) or not isinstance(v, (int, float)) \
                        or v < 0:
                    _warn(f"scoring.skill_weights[{k!r}]: expected a "
                          f"non-negative number, got {v!r}; using 1.0")
                    continue
                clean[k] = float(v)
            sc["skill_weights"] = clean

    prof = cfg.get("profile") or {}
    resume = prof.get("resume_path")
    if resume and not isinstance(resume, str):
        _warn("profile.resume_path: expected a path string")
        prof.pop("resume_path", None)
    elif resume:
        rp = Path(resume)
        rp = rp if rp.is_absolute() else ROOT / rp
        if not rp.exists():
            _warn(f"profile.resume_path: file not found ({resume})")
    variants = prof.get("resume_variants") or {}
    if not isinstance(variants, dict):
        _warn("profile.resume_variants: expected a mapping "
              "{search word: resume path}")
        prof["resume_variants"] = {}
    else:
        for key, rel in list(variants.items()):
            vp = Path(str(rel))
            vp = vp if vp.is_absolute() else ROOT / vp
            if not vp.exists():
                _warn(f"resume_variants['{key}']: file not found ({rel}) "
                      "-- that search will use the default resume")

    sea = cfg.get("search") or {}
    locs = sea.get("locations")
    if locs is not None and (not isinstance(locs, list)
                             or not all(isinstance(x, str) for x in locs)):
        _warn("search.locations: expected a list of location "
              "names -- ignoring it")
        sea["locations"] = []
    kg = sea.get("keyword_groups")
    if isinstance(kg, dict):
        cleaned = {}
        for name, keywords in kg.items():
            if not isinstance(name, str) or not isinstance(keywords, list):
                _warn("search.keyword_groups: expected named lists of keywords")
                continue
            cleaned[name] = [keyword.strip() for keyword in keywords
                             if isinstance(keyword, str) and keyword.strip()]
        sea["keyword_groups"] = cleaned
    else:
        sea["keyword_groups"] = {}
    tracks = cfg.get("tracks")
    if isinstance(tracks, dict):
        cleaned_tracks = {}
        rv = prof.setdefault("resume_variants", {})
        sw = sc.setdefault("skill_weights", {})
        for tname, spec in tracks.items():
            if not isinstance(tname, str) or not isinstance(spec, dict):
                continue
            t_entry = dict(spec)
            kws = [str(k).strip() for k in (spec.get("keywords") or [])
                   if str(k).strip()]
            t_entry["keywords"] = kws
            if not sea["keyword_groups"] and kws:
                sea["keyword_groups"][tname] = kws
            res = spec.get("resume")
            if isinstance(res, str) and res.strip():
                rv.setdefault(tname, res.strip())
                for vk in (spec.get("variant_keys") or []):
                    if str(vk).strip():
                        rv.setdefault(str(vk).strip(), res.strip())
            tskills = spec.get("skills")
            if isinstance(tskills, dict):
                for sk, wt in tskills.items():
                    sk_low = str(sk).strip().lower()
                    if sk_low:
                        try:
                            sw.setdefault(sk_low, float(wt))
                        except (TypeError, ValueError):
                            pass
            cleaned_tracks[tname] = t_entry
        cfg["tracks"] = cleaned_tracks
    else:
        cfg["tracks"] = {}
    if not any(sea["keyword_groups"].values()):
        _warn("search.keyword_groups: no searches configured")
    for section, key in ((sc, "skills"), (sea, "company_blacklist"),
                         (sea, "title_blacklist")):
        value = section.get(key)
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            _warn(f"{key}: expected a list of strings")
            section[key] = []
    return []
