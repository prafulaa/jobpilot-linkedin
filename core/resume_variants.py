"""Resume variants per search group.

IT Support, Security and Cloud are different pitches -- one resume for
all of them leaves response rate on the table. With:

    profile:
      resume_path: data/resume.pdf            # default / fallback
      resume_variants:
        SOC: data/resume_security.pdf
        Vulnerability: data/resume_security.pdf
        Cloud: data/resume_cloud.pdf

a job found by the 'SOC Analyst' search is scored against AND submitted
with resume_security.pdf. Keys match the search keyword (the job's
search_group, i.e. what found it -- not the title, so a cloud-titled job
found via an IT-support search still gets the IT-support pitch).

Everything resolves to an existing file or falls back to the default
resume; a variant pointing at a missing file never blocks an application.
"""
import re
import hashlib
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent


def variant_path_for(group: str, cfg: dict) -> Optional[Path]:
    """The matching, existing variant resume for a search group (or None).
    Keys match on word boundaries: 'SOC' matches the 'SOC Analyst' search
    but NOT 'Cloud Support Associate'. A variant pointing at a missing
    file never blocks an application -- it falls back to the default."""
    variants = (cfg.get("profile") or {}).get("resume_variants") or {}
    gl = (group or "").lower()
    if not gl:
        return None
    if isinstance(variants, dict):
        for key, rel in variants.items():
            if not isinstance(rel, str) or not rel.strip():
                # malformed YAML entry (null `SOC:`, unquoted `Cloud: 2024`)
                # must never abort the whole triage run -- skip it
                continue
            # full word boundaries on BOTH sides: 'java' must not match the
            # 'javascript' family, 'cloud' must not match 'cloudflare'
            if key and re.search(rf"\b{re.escape(str(key).lower())}\b", gl):
                cand = Path(rel)
                path = cand if cand.is_absolute() else ROOT / cand
                if path.is_file():
                    return path
    tracks = cfg.get("tracks") or {}
    if isinstance(tracks, dict):
        for tname, spec in tracks.items():
            if not isinstance(spec, dict) or not spec.get("resume"):
                continue
            keys = [tname, *(spec.get("variant_keys") or ()), *(spec.get("keywords") or ())]
            if any(k and re.search(rf"\b{re.escape(str(k).lower())}\b", gl) for k in keys):
                cand = Path(str(spec["resume"]))
                path = cand if cand.is_absolute() else ROOT / cand
                if path.is_file():
                    return path
    return None


def resolve_resume_path(job: dict, cfg: dict) -> Optional[Path]:
    """The resume to score/submit for THIS job (variant or default)."""
    p = (cfg.get("profile") or {})
    group = str((job or {}).get("search_group") or
                (job or {}).get("source") or "")
    variant = variant_path_for(group, cfg)
    if variant is not None:
        return variant
    default = Path(p.get("resume_path") or "data/resume.pdf")
    path = default if default.is_absolute() else ROOT / default
    return path if path.exists() else default


def variant_keys(cfg: dict) -> list[str]:
    return [str(k) for k in ((cfg.get("profile") or {})
                             .get("resume_variants") or {})]


def intended_resume_version(job, cfg):
    """Identify the configured local document; platform-saved selections can differ."""
    path = resolve_resume_path(job, cfg)
    try:
        return f"{path.name} sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}"
    except (OSError, AttributeError):
        return None


def resume_text_for_group(group: str, cfg: dict,
                          default_text: str,
                          loader) -> str:
    """Resume text for a search group: the matching variant's text when
    one exists, else the caller's already-parsed default text (the default
    resume is never re-parsed). `loader(path) -> str` parses a resume
    file; results are cached per resolved path."""
    variant = variant_path_for(group, cfg)
    if variant is None:
        return default_text
    cache = getattr(resume_text_for_group, "_cache", None)
    if cache is None:
        cache = resume_text_for_group._cache = {}
    try:
        stat = variant.stat()
    except OSError:
        return default_text
    key = str(variant)
    version = (stat.st_mtime_ns, stat.st_size)
    cached_version, cached_text = cache.get(key, (None, ""))
    if cached_version != version:
        try:
            cached_text = loader(variant) or ""
        except Exception:
            return default_text
        cache[key] = (version, cached_text)
    return cached_text or default_text
