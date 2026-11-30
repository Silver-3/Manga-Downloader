#!/usr/bin/env python3
r"""
compare_chapters.py - compare the newest available chapter (latest_chapters.json) with what you have on disk

QUICK START (keep this file next to latest_chapters.py and its latest_chapters.json)
    python compare_chapters.py

WHAT IT DOES
    1. Reads latest_chapters.json (written by latest_chapters.py).
    2. For every series, finds the highest chapter among the .cbz files in its folder
       ('Chapter 105.cbz' -> 105) and compares it with "newest_chapter".
    3. Prints a table (A-Z by series name) of the series that are behind, with separate columns for
       what you have, the latest chapter, how many you're missing, the status and the site.
       Nothing is downloaded or changed.

OPTIONS
    --json FILE          input file (default: latest_chapters.json next to this script)
    --dir DIR            library folder; series are looked up as DIR/<name> instead of the saved "path"
    --only TEXT          only series whose name contains TEXT (case-insensitive); repeatable
    --all                also list series that are up to date / unknown / have no folder
    --include-finished   also list finished series that are up to date
    --gaps               add a Gaps column: whole chapters missing below your newest local chapter
    --names-only         print only the names of series that are behind (handy for scripting)
    --width N            truncate series names to N characters (default 50, 0 = never)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_JSON = HERE / "latest_chapters.json"

_CH = re.compile(r"(?:chapter|ch\.?)\s*(\d+(?:\.\d+)?)", re.I)
_ANY = re.compile(r"\d+(?:\.\d+)?")


def chapter_number(stem: str) -> float | None:
    """'Chapter 105.5' -> 105.5; falls back to the first number in the name."""
    m = _CH.search(stem) or _ANY.search(stem)
    if not m:
        return None
    return float(m.group(1) if m.lastindex else m.group())


def local_chapters(folder: Path) -> list[float]:
    nums = (chapter_number(f.stem) for f in folder.glob("*.cbz"))
    return sorted({n for n in nums if n is not None})


def fmt(n: float | None) -> str:
    return "-" if n is None else f"{n:g}"


def missing_whole(have: list[float], upto: float) -> list[int]:
    """Whole chapter numbers 1..upto that are not on disk (chapter 0 is ignored)."""
    got = {int(n) for n in have}
    return [i for i in range(1, int(upto) + 1) if i not in got]


def ranges(nums: list[int]) -> str:
    out, start, prev = [], None, None
    for n in nums:
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            out.append((start, prev))
            start = prev = n
    if start is not None:
        out.append((start, prev))
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in out) or "-"


def clip(text: str, width: int) -> str:
    return text if not width or len(text) <= width else text[: width - 1] + "…"


def print_table(headers: list[str], rows: list[list[str]], right: set[int] = frozenset()) -> None:
    """Aligned table with ' | ' between columns. Columns in `right` are right-aligned."""
    widths = [max(len(h), *(len(r[i]) for r in rows)) for i, h in enumerate(headers)]

    def line(cells: list[str]) -> str:
        parts = [c.rjust(widths[i]) if i in right else c.ljust(widths[i]) for i, c in enumerate(cells)]
        return " | ".join(parts).rstrip()

    print(line(headers))
    print("-+-".join("-" * w for w in widths))
    for r in rows:
        print(line(r))


def main() -> int:
    ap = argparse.ArgumentParser(description="Compare latest available chapters with what is on disk")
    ap.add_argument("--json", metavar="FILE", default=str(DEFAULT_JSON))
    ap.add_argument("--dir", metavar="DIR")
    ap.add_argument("--only", action="append", metavar="TEXT")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--include-finished", action="store_true")
    ap.add_argument("--gaps", action="store_true")
    ap.add_argument("--names-only", action="store_true")
    ap.add_argument("--width", type=int, default=50, metavar="N")
    args = ap.parse_args()

    jpath = Path(args.json)
    try:
        data = json.loads(jpath.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        sys.exit(f"Can't read {jpath} ({e}). Run latest_chapters.py first.")
    if not isinstance(data, list):
        sys.exit(f"{jpath} should hold a JSON list of series objects.")

    wanted = [t.casefold() for t in args.only] if args.only else None
    root = Path(args.dir) if args.dir else None

    behind, current, unknown, no_folder = [], [], [], []
    for e in data:
        name = e.get("name", "")
        if wanted and not any(t in name.casefold() for t in wanted):
            continue
        folder = root / name if root else Path(e.get("path", ""))
        newest = e.get("newest_chapter")
        try:
            newest_f = float(newest) if newest is not None else None
        except ValueError:
            newest_f = None

        if not folder.is_dir():
            no_folder.append(name)
            continue
        have = local_chapters(folder)
        mine = have[-1] if have else None
        row = {"name": name, "have": mine, "newest": newest_f, "site": e.get("newest_site", "") or "",
               "finished": e.get("finished") is True, "status": e.get("status", "") or "",
               "count": len(have), "all": have}

        if newest_f is None:
            unknown.append(row)
        elif mine is None or mine < newest_f:
            row["diff"] = newest_f - (mine or 0)
            behind.append(row)
        else:
            current.append(row)

    key = lambda r: (r["name"] if isinstance(r, dict) else r).casefold()
    for lst in (behind, current, unknown):
        lst.sort(key=key)
    no_folder.sort(key=str.casefold)

    if args.names_only:
        for r in behind:
            print(r["name"])
        return 0

    def gaps_cell(r) -> str:
        return ranges(missing_whole(r["all"], r["have"])) if r["have"] else "-"

    if behind:
        print(f"BEHIND ({len(behind)})")
        headers = ["Series", "Have", "Latest", "Missing", "Finished", "Status", "Site"]
        if args.gaps:
            headers.append("Gaps")
        rows = []
        for r in behind:
            row = [clip(r["name"], args.width), fmt(r["have"]), fmt(r["newest"]), f"{r['diff']:g}",
                   "yes" if r["finished"] else "no", r["status"] or "-", r["site"] or "-"]
            if args.gaps:
                row.append(gaps_cell(r))
            rows.append(row)
        print_table(headers, rows, right={1, 2, 3})
    else:
        print("Nothing is behind.")

    if args.all or args.include_finished:
        pool = current if args.all else [r for r in current if r["finished"]]
        if pool:
            print(f"\nUP TO DATE ({len(pool)})")
            headers = ["Series", "Have", "Latest", "Finished", "Status"]
            if args.gaps:
                headers.append("Gaps")
            rows = []
            for r in pool:
                row = [clip(r["name"], args.width), fmt(r["have"]), fmt(r["newest"]),
                       "yes" if r["finished"] else "no", r["status"] or "-"]
                if args.gaps:
                    row.append(gaps_cell(r))
                rows.append(row)
            print_table(headers, rows, right={1, 2})
    elif args.gaps:
        gapped = [(r, gaps_cell(r)) for r in current if r["have"] and missing_whole(r["all"], r["have"])]
        if gapped:
            print(f"\nUP TO DATE BUT WITH GAPS ({len(gapped)})")
            print_table(["Series", "Have", "Gaps"],
                        [[clip(r["name"], args.width), fmt(r["have"]), g] for r, g in gapped], right={1})

    if args.all:
        if unknown:
            print(f"\nNO LATEST KNOWN ({len(unknown)})  (latest_chapters.py found nothing yet)")
            print_table(["Series", "Have"],
                        [[clip(r["name"], args.width), fmt(r["have"])] for r in unknown], right={1})
        if no_folder:
            print(f"\nFOLDER NOT FOUND ({len(no_folder)})")
            print_table(["Series"], [[clip(n, args.width)] for n in no_folder])

    print(f"\nSummary: {len(behind)} behind, {len(current)} up to date, "
          f"{len(unknown)} unknown, {len(no_folder)} folder not found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
