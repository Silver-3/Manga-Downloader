#!/usr/bin/env python3
r"""
latest_chapters.py - find the newest available chapter of every series in your Stump library

QUICK START (keep this file next to manga_search.py, manga_dl.py and stump.env)
    python latest_chapters.py

WHAT IT DOES
    1. Reads STUMP_DIR from the environment, or from stump.env / .env next to this script.
    2. Every sub-folder of STUMP_DIR is one series (the folder name is the search query).
    3. Each series is searched with manga_search.search_all(); the search stops once 3 sites have it,
       and the newest chapter number across those sites is kept.
    4. Everything is saved to latest_chapters.json as a list of objects:
           {
             "name":           "Solo Leveling",
             "path":           "/mnt/storage/Books/Manga/Solo Leveling",
             "newest_chapter": "200",
             "finished":       false,
             "status":         "ongoing",                 (as read from the series page, when it shows one)
             "newest_site":    "mangafire.to",            (which site had that chapter)
             "checked_at":     "2026-11-30T05:12:09+00:00"
           }
    5. "finished" is set automatically: after the chapter search, the series page that was found is read
       with manga_metadata.py (the same "status:" line it prints, e.g. completed / ongoing), reusing the
       URLs the search already found. If the status is completed, the series is marked "finished": true
       and "status" is stored.
    6. If the JSON already exists it is read first: any series with "finished": true is skipped
       (its entry is left exactly as it is). You can also set "finished" by hand. The script only ever
       changes it from false to true.

    The JSON is saved after every series, so Ctrl-C or a crash loses nothing. If a search finds nothing
    (site down, no match) the old newest_chapter is kept rather than overwritten with null.

OPTIONS
    --dir DIR            library folder (default: STUMP_DIR)
    --json FILE          output file (default: latest_chapters.json next to this script)
    --only TEXT          only series whose name contains TEXT (case-insensitive); repeatable
    --include-finished   check series marked finished too
    --require-local      only mark a completed series finished once the folder has its newest chapter
    --no-status          don't read the series status (finished is then only ever set by hand)
    --stop-after N       stop searching a series once N sites have it (default 3)
    --workers N          sites searched at the same time (default 2, same as mangacli.sh)
    --headed             show the browser
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_JSON = HERE / "latest_chapters.json"
DEFAULT_STUMP_DIR = "/mnt/storage/Books/Manga"      # same default as mangacli.sh


def load_env() -> None:
    """KEY=value lines from stump.env / .env next to this script (variables already set win)."""
    for fname in ("stump.env", ".env"):
        f = HERE / fname
        if not f.is_file():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip().removeprefix("export ").strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip("'\""))


def series_folders(root: Path) -> list[Path]:
    return sorted((p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")),
                  key=lambda p: p.name.casefold())


def load_entries(path: Path) -> dict[str, dict]:
    """Existing JSON as {path: entry}. A missing or unreadable file starts fresh."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        sys.exit(f"Can't read {path} ({e}). Fix or delete it, nothing was changed.")
    if not isinstance(data, list):
        sys.exit(f"{path} should hold a JSON list of series objects. Nothing was changed.")
    return {e["path"]: e for e in data if isinstance(e, dict) and e.get("path")}


def save_entries(path: Path, entries: dict[str, dict]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(list(entries.values()), indent=2, ensure_ascii=False) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)                                  # atomic: never a half-written file


def _num(text: str) -> str | None:
    m = re.search(r"\d+(?:\.\d+)?", text or "")
    return m.group() if m else None


def newest_from(results) -> tuple[str, str] | None:
    """(chapter number, site) of the highest chapter across the sites searched; the first
    (fastest) site wins a tie."""
    best: tuple[float, str, str] | None = None
    for r in results:
        if r.error or not r.series:
            continue
        s = r.series[0]
        cands = [(c.value, c.num) for c in s.chapters]
        if not cands and s.latest:                         # chapter list blocked: use the listing's latest
            n = _num(s.latest)                             # "Chapter 7" -> "7"
            if n is not None:
                cands = [(float(n), n)]
        if not cands:
            continue
        value, num = max(cands)
        if best is None or value > best[0]:
            best = (value, num, r.domain)
    return (best[1], best[2]) if best else None


def series_urls(results, first_domain: str) -> list[str]:
    """Series page URLs found by the search, the site that had the newest chapter first."""
    rows = [(r.domain, r.series[0].url) for r in results
            if not r.error and r.series and getattr(r.series[0], "url", "")]
    rows.sort(key=lambda x: x[0] != first_domain)          # stable: keeps search order otherwise
    return [u for _, u in rows]


def read_status(name: str, urls: list[str], headed: bool) -> str | None:
    """The series status (lower-case, e.g. 'completed') from the first page that shows one."""
    from manga_metadata import fetch_all                   # heavy import: only when needed
    for url in urls:
        try:
            metas = fetch_all(name, urls=[url], headed=headed)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print(f"    status check failed: {type(e).__name__}: {e}", file=sys.stderr)
            continue
        for m in metas:
            if getattr(m, "status", ""):
                return m.status.strip().lower()
    return None


def is_completed(status: str) -> bool:
    return bool(re.search(r"complet|finish|\bended\b", status))


def local_newest(folder: Path) -> float | None:
    """Highest chapter number among the .cbz files in the folder ('Chapter 105.cbz' -> 105)."""
    nums = [float(n) for f in folder.glob("*.cbz") if (n := _num(f.stem))]
    return max(nums) if nums else None


def main() -> int:
    ap = argparse.ArgumentParser(description="Find the newest available chapter of every series in STUMP_DIR")
    ap.add_argument("--dir", metavar="DIR", help="library folder (default: STUMP_DIR)")
    ap.add_argument("--json", metavar="FILE", default=str(DEFAULT_JSON), help="output file")
    ap.add_argument("--only", action="append", metavar="TEXT", help="only series whose name contains TEXT")
    ap.add_argument("--include-finished", action="store_true", help="check finished series too")
    ap.add_argument("--require-local", action="store_true")
    ap.add_argument("--no-status", action="store_true")
    ap.add_argument("--stop-after", type=int, default=3, metavar="N")
    ap.add_argument("--workers", type=int, default=2, metavar="N")
    ap.add_argument("--headed", action="store_true")
    args = ap.parse_args()

    load_env()
    root = Path(args.dir or os.environ.get("STUMP_DIR") or DEFAULT_STUMP_DIR)
    if not root.is_dir():
        sys.exit(f"Library folder not found: {root}  (set STUMP_DIR in stump.env)")

    out_path = Path(args.json)
    entries = load_entries(out_path)

    folders = series_folders(root)
    if args.only:
        wanted = [t.casefold() for t in args.only]
        folders = [p for p in folders if any(t in p.name.casefold() for t in wanted)]

    from manga_search import search_all                    # heavy import (playwright): only when needed

    total = len(folders)
    checked = skipped = failed = 0
    try:
        for i, folder in enumerate(folders, 1):
            key = str(folder)
            entry = entries.get(key)
            if entry and entry.get("finished") is True and not args.include_finished:
                skipped += 1
                print(f"[{i}/{total}] {folder.name}: finished, skipped")
                continue

            print(f"[{i}/{total}] {folder.name} ...", flush=True)
            try:
                results = search_all(folder.name, stop_after=args.stop_after,
                                     workers=args.workers, headed=args.headed)
                found = newest_from(results)
            except KeyboardInterrupt:
                raise
            except Exception as e:                         # one bad series must not stop the run
                print(f"    search failed: {type(e).__name__}: {e}", file=sys.stderr)
                found = None

            entry = entries.setdefault(key, {"name": folder.name, "path": key,
                                             "newest_chapter": None, "finished": False})
            entry["name"] = folder.name
            if found:
                entry["newest_chapter"], entry["newest_site"] = found
                entry["checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                checked += 1
                print(f"    newest: {found[0]}  ({found[1]})")
                if not args.no_status and entry.get("finished") is not True:
                    status = read_status(folder.name, series_urls(results, found[1]), args.headed)
                    if status:
                        entry["status"] = status
                    if status and is_completed(status):
                        have = local_newest(folder) if args.require_local else None
                        if not args.require_local or (have is not None and have >= float(found[0])):
                            entry["finished"] = True
                            print(f"    status: {status} -> marked finished")
                        else:
                            print(f"    status: {status}, but the folder has "
                                  f"{'no chapters' if have is None else f'chapter {have:g}'} of {found[0]}: "
                                  f"not marked finished yet")
                    elif status:
                        print(f"    status: {status}")
            else:
                failed += 1
                print(f"    nothing found (kept: {entry['newest_chapter']})")
            save_entries(out_path, entries)
    except KeyboardInterrupt:
        print("\nInterrupted - progress so far is saved.", file=sys.stderr)
        return 130

    print(f"\nDone: {checked} updated, {failed} not found, {skipped} finished (skipped). -> {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
