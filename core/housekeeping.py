"""Retention for data/qa: keep the newest N files per debug prefix.

Parked pages, failure screenshots, and dry-run captures are gold when a
selector drifts -- and unbounded the folder grows forever (200+ files,
50+ MB in normal use). Prune keeps the freshest evidence per kind and
deletes the rest; recon HTML for outcomes calibration is kept newest 3.

Dry-run screenshots are written next to the databases in data/ (not
data/qa), so prune_qa also sweeps the data root for those prefixes --
otherwise they grow forever, silently.
"""
from pathlib import Path
from typing import Dict

# prefix -> how many newest files to keep
KEEP = {
    "parked_": 40,
    "hs_parked_": 40,
    "fail_": 20,
    "hs_fail_": 20,
    "dry_run_": 20,
    "dry_run_hs_": 20,
    "in_parked_": 40,
    "in_fail_": 20,
    "dry_run_in_": 20,
    "outcomes_recon_li": 3,
    "outcomes_recon_hs": 3,
    "outcomes_recon_in": 3,
}


def keep_map(n: int) -> Dict[str, int]:
    """`--keep N` budget for EVERY capture prefix this module knows
    about -- derived from KEEP so a new site's prefixes cannot be
    missed (the old hard-coded CLI tuples never pruned Indeed's)."""
    return {prefix: n for prefix in KEEP}


def _mtime(p: Path) -> float:
    """0.0 for files that vanish mid-run (workers write captures while
    prune sorts them) instead of a FileNotFoundError."""
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _prune_dir(directory: Path, keep: Dict[str, int]) -> dict:
    if not directory.is_dir():
        return {"kept": 0, "deleted": 0, "freed_kb": 0}
    by_prefix: Dict[str, list] = {}
    other = []
    for f in sorted(directory.iterdir()):
        if not f.is_file():
            continue
        # longest matching prefix wins: "dry_run_" must not swallow
        # "dry_run_hs_" files into its budget
        match = max((p for p in keep if f.name.startswith(p)),
                    key=len, default=None)
        if match:
            by_prefix.setdefault(match, []).append(f)
        else:
            other.append(f)      # untouched: user files, fixtures, etc.
    deleted, freed = 0, 0
    kept_count = len(other)
    for prefix, files in by_prefix.items():
        files.sort(key=_mtime, reverse=True)
        for f in files[:keep[prefix]]:
            kept_count += 1
        for f in files[keep[prefix]:]:
            try:
                freed += f.stat().st_size // 1024
                f.unlink()
                deleted += 1
            except OSError:
                kept_count += 1
    return {"kept": kept_count, "deleted": deleted, "freed_kb": freed}


def prune_qa(qa_dir: Path, keep: Dict[str, int] = None) -> dict:
    """Delete all but the newest `keep[prefix]` files per prefix in the
    qa dir, plus dry-run screenshots in its parent (the data root).
    Returns counters. Never touches anything that matches no prefix."""
    keep = keep or KEEP
    out = _prune_dir(Path(qa_dir), keep)
    root = _prune_dir(Path(qa_dir).parent,
                      {k: v for k, v in keep.items()
                       if k.startswith("dry_run_")})
    return {k: out[k] + root[k] for k in out}


def qa_size_mb(qa_dir: Path) -> float:
    qa_dir = Path(qa_dir)
    if not qa_dir.is_dir():
        return 0.0
    total = sum(f.stat().st_size for f in qa_dir.rglob("*")
                if f.is_file())
    return round(total / (1024 * 1024), 1)
