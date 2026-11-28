#!/usr/bin/env python3
"""
site_scores.py - per-site speed scores, shared by test_sites.py, manga_dl.py, manga_search.py, mangacli.sh

The scores live in site_scores.json next to this file (written by test_sites.py):
    {"asurascans.com": {"score": 4.2, "ok": 10, "tried": 10, "seconds": 142.9, ...}, ...}

score = pages downloaded per minute (wall clock, 3 chapters in parallel, so chapter length doesn't matter) x the
success rate (ok/tried). Fast sites score high; unreliable sites are pulled down twice (fewer chapters
and the success-rate multiplier), so a site that fails quickly can't rank first.
A site that was never tested (or failed every chapter) scores 0.

    from site_scores import site_score, load_scores
    site_score("mangadex.org")     # float
"""
from __future__ import annotations

import json
import os
from pathlib import Path

SCORES_FILE = Path(__file__).resolve().with_name("site_scores.json")


def _key(domain: str) -> str:
    return domain.lower().removeprefix("www.")


def load_scores(path: str | Path | None = None) -> dict:
    p = Path(path) if path else SCORES_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def site_score(domain: str, scores: dict | None = None) -> float:
    """The site's speed score (0.0 when it has not been tested)."""
    entry = (scores if scores is not None else load_scores()).get(_key(domain)) or {}
    try:
        return float(entry.get("score") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def save_entry(domain: str, entry: dict, path: str | Path | None = None) -> None:
    """Add / replace one site's entry (written atomically, so an interrupted run keeps earlier results)."""
    p = Path(path) if path else SCORES_FILE
    data = load_scores(p)
    data[_key(domain)] = entry
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def ranked(domains: list[str]) -> list[str]:
    """Domains best score first; equal scores keep their given order."""
    scores = load_scores()
    return sorted(domains, key=lambda d: -site_score(d, scores))
