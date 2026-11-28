#!/usr/bin/env python3
r"""
test_sites.py - benchmark every supported site and give it a speed score

For each site (ONE SITE AT A TIME):
  1. search it for a test series (manga_search.py logic) and take the same first N chapters
     (default 10: chapters 1-10, so every site downloads comparable work)
  2. download them with manga_dl.py, 3 at a time (sites that need a shared browser profile,
     e.g. toonkotsu.com, run 1 at a time like mangacli.sh does)
  3. score = PAGES downloaded per minute of wall-clock time (searching is not timed; counting pages
     means long and short chapters weigh the same),
     multiplied by the success rate (ok/tried), so unreliable sites rank lower

Results go to site_scores.json after every site (so Ctrl+C keeps what is done). manga_dl.py --sites,
manga_search.py and mangacli.sh read that file and put higher scores higher in their lists.

USAGE
    python test_sites.py                         # every site
    python test_sites.py --sites mangadex,mangafire
    python test_sites.py --only-missing          # skip sites that already have a score
    python test_sites.py --redo-failed           # only sites that are untested or scored 0
    python test_sites.py --query "Solo Leveling" --query "One Piece"
                                                 # series tried in order until one is found on the site
    python test_sites.py --chapters 10 --jobs 3 --timeout 420
    python test_sites.py --dl-args "--profile cf_profile"    # extra flags for manga_dl.py
    python test_sites.py --headed                # show the browsers (Cloudflare checks)
    python test_sites.py --show                  # just print the saved scores

NOTES
    - A site where the test series can't be found (or search fails) gets score 0 and an error note;
      try another --query for it:  python test_sites.py --sites SITE --query "other series"
    - Downloaded files are written to a temp folder and deleted afterwards.
    - Speed depends on your connection and the time of day; re-run a site any time with --sites.
"""
from __future__ import annotations

import argparse
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from manga_dl import SITES, supported_sites
from manga_search import search_all, site_cfg
from site_scores import load_scores, save_entry, site_score

HERE = Path(__file__).resolve().parent
DL_SCRIPT = HERE / "manga_dl.py"
DEFAULT_QUERIES = [
    "Solo Leveling", "One Piece", "Tower of God", "The Demon King Overrun by Heroes",
    "Demonic Emperor", "The Rebirth of the Demon God", "The Ramparts of Ice",
    "Black Clover", "The Player Purge", "Stop! I'm Falling For You",
]
# sites whose catalogue lacks the default series: tried first for that site (series from its example URL)
SITE_QUERIES = {"en-thunderscans.com": ["I Died 999999 Times"]}
MAX_ATTEMPTS = 10        # different series tried when every chapter of a series fails (wrong series / licensed)


def pick_chapters(chapters, n: int):
    """The first n whole-number chapters (1, 2, 3 ... not 1.1 / 1.5): same kind of work for every site.
    They don't have to start at 1: a series whose list begins 1.1, 1.2 ... 5, 6 starts at 5."""
    whole = [c for c in chapters if c.value >= 1 and float(c.value).is_integer()]
    return sorted(whole, key=lambda c: c.value)[:n]


def find_chapters(domain: str, queries: list[str], n: int, args):
    """(query, series title, chapters, error) for the first query the site has with chapters."""
    last_err = "series not found"
    for q in queries:
        try:
            res = search_all(q, [domain], headed=args.headed, series_per_site=1, stop_after=0,
                             include_mirrors=True, site_timeout=args.search_timeout)[0]
        except Exception as e:
            last_err = f"{type(e).__name__}: {(str(e).splitlines() or [''])[0]}"[:200]
            continue
        if res.error:
            last_err = res.error
            continue
        if res.series and res.series[0].chapters:
            chs = pick_chapters(res.series[0].chapters, n)
            if chs:
                return q, res.series[0].title, chs, ""
        last_err = f"{q!r}: no chapters found"
    return "", "", [], last_err


def count_pages(folder: Path) -> int:
    """Page images inside the .cbz file(s) in folder (ComicInfo.xml is not a page)."""
    n = 0
    for cbz in folder.glob("*.cbz"):
        try:
            with zipfile.ZipFile(cbz) as zf:
                n += sum(1 for name in zf.namelist() if not name.lower().endswith(".xml"))
        except Exception:
            pass
    return n


_PRINT_LOCK = threading.Lock()
_DONE = {"n": 0, "total": 0, "ok": 0, "jobs": 3, "abort": False}


def download_one(idx: int, url: str, root: Path, extra: list[str], timeout: int, label: str = "") -> dict:
    if _DONE["abort"]:                      # the first batch all failed: don't waste minutes on the rest
        return {"url": url, "ok": False, "seconds": 0.0, "error": "skipped (first batch all failed)", "pages": 0}
    out = root / str(idx)
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    ok, err, pages = False, "", 0
    try:
        p = subprocess.run([sys.executable, str(DL_SCRIPT), url, "-o", str(out), *extra],
                           capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, cwd=str(HERE))
        ok = p.returncode == 0 and any(out.glob("*.cbz"))
        if ok:
            pages = count_pages(out)
        if not ok:
            lines = ((p.stderr or "") + (p.stdout or "")).strip().splitlines()
            err = lines[-1][:160] if lines else f"exit {p.returncode}"
    except subprocess.TimeoutExpired:
        err = f"timed out after {timeout}s"
    except Exception as e:
        err = f"{type(e).__name__}: {e}"[:160]
    secs = round(time.time() - t0, 1)
    with _PRINT_LOCK:                       # live progress: one line per finished chapter
        _DONE["n"] += 1
        _DONE["ok"] += int(ok)
        if _DONE["n"] >= _DONE["jobs"] and _DONE["ok"] == 0 and not _DONE["abort"]:
            _DONE["abort"] = True
            print(f"    first {_DONE['n']} chapters all failed: skipping the rest of this site",
                  file=sys.stderr, flush=True)
        print(f"    [{_DONE['n']}/{_DONE['total']}] chapter {label}: {'ok, ' + str(pages) + ' pages' if ok else 'FAILED'} "
              f"in {secs:.0f}s" + (f"  ({err})" if err else ""), file=sys.stderr, flush=True)
    return {"url": url, "ok": ok, "seconds": secs, "error": err, "pages": pages}


def run_chapters(domain: str, chapters, args):
    """Download the chapters (jobs at a time); returns (results, wall seconds, jobs)."""
    extra = shlex.split(args.dl_args or "")
    shared_profile = "--profile" in extra or bool(SITES.get(domain, {}).get("default_profile"))
    jobs = 1 if shared_profile else args.jobs          # one shared browser profile: one at a time
    _DONE.update(n=0, total=len(chapters), ok=0, jobs=jobs, abort=False)
    tmp = Path(tempfile.mkdtemp(prefix="test_sites_"))
    try:
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            futs = [pool.submit(download_one, i, c.url, tmp, extra, args.timeout, c.num)
                    for i, c in enumerate(chapters)]
            results = [f.result() for f in futs]
        wall = time.time() - t0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return results, wall, jobs


def test_site(domain: str, args) -> dict:
    entry = {"score": 0.0, "tested": datetime.now().strftime("%Y-%m-%d %H:%M"),
             "ok": 0, "tried": 0, "pages": 0, "seconds": 0.0, "jobs": 0, "query": "", "series": "", "error": ""}
    queries = args.query or (SITE_QUERIES.get(domain, []) + DEFAULT_QUERIES)
    errors: list[str] = []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        print(f"  searching for a test series ...", file=sys.stderr, flush=True)
        q, title, chapters, err = find_chapters(domain, queries, args.chapters, args)
        if not chapters:
            errors.append(err)
            break
        queries = [x for x in queries if x != q]       # never test the same series twice
        print(f"  {title!r}: downloading chapters {chapters[0].num}-{chapters[-1].num} "
              f"({len(chapters)}) ...", file=sys.stderr, flush=True)
        results, wall, jobs = run_chapters(domain, chapters, args)
        ok = sum(1 for r in results if r["ok"])
        bad = [f"ch {chapters[i].num}: {r['error']}" for i, r in enumerate(results) if not r["ok"]]
        pages = sum(r.get("pages", 0) for r in results)
        score = round(pages / (wall / 60) * (ok / len(results)), 1) if ok and wall > 0 else 0.0
        entry.update(ok=ok, tried=len(results), pages=pages, seconds=round(wall, 1), jobs=jobs, query=q,
                     series=title, score=score)
        entry["error"] = "; ".join(bad[:3])
        if ok or not queries:
            return entry
        print(f"  nothing downloaded from {title!r}: trying another series ({attempt}/{MAX_ATTEMPTS})",
              file=sys.stderr, flush=True)
    if not entry["error"]:
        entry["error"] = "; ".join(e for e in errors if e) or "series not found"
    return entry


def show(domains: list[str]) -> None:
    scores = load_scores()
    rows = sorted(domains, key=lambda d: (-site_score(d, scores), d))
    print(f"\n{'SCORE':>8}  {'OK':>5}  {'PAGES':>6}  {'TIME':>7}  {'SITE':<28} NOTE")
    for d in rows:
        e = scores.get(d)
        if not e:
            print(f"{'-':>8}  {'-':>5}  {'-':>6}  {'-':>7}  {d:<28} not tested")
            continue
        note = e.get("error") or ""
        print(f"{e.get('score', 0):>8.1f}  {e.get('ok', 0):>2}/{e.get('tried', 0):<2}  "
              f"{e.get('pages', '?'):>6}  {e.get('seconds', 0):>6.0f}s  {d:<28} {note[:70]}")
    print("\nscore = pages downloaded per minute x success rate (higher = faster / more reliable)")


def main() -> None:
    ap = argparse.ArgumentParser(description="Benchmark the supported sites and score them by download speed")
    ap.add_argument("--sites", help="comma list of sites (substring match), default all")
    ap.add_argument("--query", action="append", metavar="NAME",
                    help=f"test series (repeatable, tried in order). Default: {', '.join(DEFAULT_QUERIES)}")
    ap.add_argument("--chapters", type=int, default=10, help="chapters to download per site (default 10)")
    ap.add_argument("--jobs", type=int, default=3, help="chapters downloaded in parallel (default 3)")
    ap.add_argument("--timeout", type=int, default=420, help="seconds allowed per chapter (default 420)")
    ap.add_argument("--search-timeout", type=float, default=240, help="seconds allowed for the chapter list")
    ap.add_argument("--dl-args", help='extra flags for manga_dl.py, e.g. "--profile cf_profile"')
    ap.add_argument("--only-missing", action="store_true", help="skip sites that already have a score")
    ap.add_argument("--redo-failed", action="store_true",
                    help="test only sites that are untested or scored 0")
    ap.add_argument("--headed", action="store_true", help="show the browser window")
    ap.add_argument("--show", action="store_true", help="print the saved scores and exit")
    args = ap.parse_args()

    known = [r["domain"] for r in supported_sites()]
    mirrors = {d for d in known if site_cfg(d).get("mirror_of")}
    if args.sites:
        wanted = [w.strip().lower() for w in args.sites.split(",") if w.strip()]
        domains = [d for d in known if any(w in d for w in wanted) and (d not in mirrors or d in wanted)]
    else:
        domains = [d for d in known if d not in mirrors]
    if not domains:
        sys.exit("No matching sites (see: python manga_dl.py --sites).")

    if args.show:
        show(domains)
        return

    if args.only_missing:
        have = load_scores()
        domains = [d for d in domains if d not in have]
    if args.redo_failed:
        have = load_scores()
        domains = [d for d in domains if site_score(d, have) == 0]
    domains.sort()                       # stable test order; the ranking comes from the scores
    print(f"Testing {len(domains)} site(s), one at a time: {args.chapters} chapters, "
          f"{args.jobs} in parallel each.", file=sys.stderr)

    t_all = time.time()
    for i, d in enumerate(domains, 1):
        print(f"[{i}/{len(domains)}] {d}", file=sys.stderr, flush=True)
        try:
            entry = test_site(d, args)
        except KeyboardInterrupt:
            print("\ninterrupted: scores so far are saved.", file=sys.stderr)
            break
        except Exception as e:
            entry = {"score": 0.0, "tested": datetime.now().strftime("%Y-%m-%d %H:%M"), "ok": 0,
                     "tried": 0, "seconds": 0.0, "jobs": 0, "query": "", "series": "",
                     "error": f"{type(e).__name__}: {(str(e).splitlines() or [''])[0]}"[:200]}
        save_entry(d, entry)
        print(f"      score {entry['score']:.1f}  ({entry['ok']}/{entry['tried']} ok, {entry.get('pages', 0)} pages in {entry['seconds']:.0f}s)"
              + (f"  ! {entry['error']}" if entry["error"] else ""), file=sys.stderr, flush=True)

    print(f"\nDone in {(time.time() - t_all) / 60:.1f} min. Scores saved to site_scores.json")
    show(domains)


if __name__ == "__main__":
    main()
