#!/usr/bin/env python3
r"""
manga_search.py - search the sites manga_dl.py supports for a series and count its chapters

QUICK START (same setup as manga_dl.py; keep both files in the same folder)
    python manga_search.py "tower of god"

USAGE
    python manga_search.py NAME [--sites a,b] [--links] [--urls [FILE]] [--json FILE] [--debug]
    python manga_search.py --list-sites                  # which sites will be searched

OUTPUT
    One row per site that has the series: chapter count, chapter range, matched title.
    Sites with no match, and sites that errored, are listed underneath.
    --links     also print every chapter link found (sorted by chapter number) and, when the
                chapter number is in the URL, the URL pattern  .../chapter-{n}  (groundwork for
                guessing chapters the site's list doesn't show)
    --json F    write everything (sites, series, chapter links) to F
    --urls [F]  write the chapter links of the best site (most chapters) to F (default
                urls.txt), one per line in chapter order, ready for:
                    python manga_dl.py --list urls.txt

OPTIONS
    --stop-after N      stop searching once N sites have a match (default 3; 0 = search every
                        site). Sites are tried in the order --list-sites shows them.
    --urls-site SITE    with --urls: take the links from this site instead of the best one
    --sites a,b         only these sites (substring match: --sites fanfox,mangadex)
    --include-mirrors   also search sites that mirror another one (m.fanfox.net)
    --series-per-site N open the top N matching series per site and count chapters (default 1)
    --max-results N     keep up to N matching series per site in the report (default 5)
    --min-score X       how close a result title must be to your query, 0-1 (default 0.6)
    --headed            show the browser (needed to click a Cloudflare check)
    --profile DIR       reuse cookies between runs, same as manga_dl.py:
                            python manga_search.py "x" --sites SITE --headed --profile cf_profile
    --debug             write debug/debug_search_<domain>.txt / _results.png|html / _series.png|html
    --probe             for --sites SITE: try EVERY known search-URL pattern and report which
                        ones produce results (use it when a site's search URL is wrong)

TUNING A SITE (the same loop as manga_dl.py)
    1. python manga_search.py "series you know exists there" --sites SITE --debug
    2. Read debug/debug_search_SITE.txt. It lists the search URL tried, every scored link on the
       results page, and the chapter-link groups found on the series page.
    3. Wrong/zero results?  Run with --probe, copy the pattern that worked into
       SEARCH[SITE]["search"].  Results found but wrong ones picked?  Set "result_selector".
       Chapter count wrong?  Set "chapter_selector" (and "number_from" / "chapters_url").
       Send the .txt (+ .html) and I can write the config for you.
    4. When the site gives right answers, change its "status" to "working" (this is the
       "search" status in supported_sites.json; the "download" status lives in manga_dl.py).

SITE CONFIG KEYS (SEARCH dict below; all optional)
    host             hostname to use if it differs from the domain (e.g. "www.mangago.me")
    search           list of search URL paths/templates, {q} = url-encoded query; tried in order
    result_selector  CSS selector for the <a> elements of search results (default: any link
                     whose text matches the query)
    result_wait      CSS selector to wait for on the results page (JS-rendered sites)
    chapters_url     (regex, replacement) turning the series URL into the full chapter-list URL
    chapter_selector CSS selector for the chapter <a> elements (default: biggest group of
                     links that look like chapters)
    next_selector    CSS selector of the pager's "next page" button, for chapter lists split into
                     pages: it is clicked until it is gone/disabled, collecting links from every
                     page (set chapter_selector too, so the page change can be detected)
    page_delay       ms to wait between pages (sites that rate-limit the pager)
    total_regex      regex with one group matching the list's total row count in the page text
                     ("of 394 items"); lets the report say when fewer rows were read
    challenge_selector  CSS selector of a "verify you're human" popup. With --headed the run waits
                     (up to 5 min) for you to solve it; headless it stops and says so
    series_wait      CSS selector to wait for on the series page
    number_from      "text" or "href": where to read the chapter number (default: text, then href)
    bare_numbers     chapter links whose text is just "12" or "#12" count too
    chapters_api     {"url": "/api/...{id}", "chapter_url": "/read/{id}/{cid}"}: fetch the full chapter
                     list from a JSON endpoint instead of reading links (sites whose page only
                     renders part of the list). {id} = last part of the series URL, {cid} = the
                     chapter's id. Falls back to reading links if the call fails.
    mirror_of        domain this site duplicates (skipped unless named with --sites)
    disabled         True = skipped in normal searches (unless named with --sites)
    handler          "mangadex" = official API, no browser

USING IT FROM OTHER SCRIPTS
    from manga_search import search_all
    results = search_all("tower of god", sites=["mangadex.org"])      # list of SiteResult

KNOWN LIMITS
    Search URLs for most sites are GUESSES until you run them (status "guess"). Chapter counts
    are the number of distinct chapter numbers the series page shows; sites that load the list
    lazily or in pages may under-count until their config is tuned.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import traceback
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import quote, quote_plus, urlparse, urlunparse

from playwright.sync_api import sync_playwright

from manga_dl import (BROWSER_ARGS, DEBUG_DIR, HIDE_WEBDRIVER, MD_API, UA, VIEWPORT, _api_json,
                      site_tag, supported_sites, wait_for_cloudflare)

# ---- tunables ---------------------------------------------------------------
MIN_SCORE = 0.6         # a result's title must score at least this against the query
MAX_RESULTS = 5         # matching series kept per site
SERIES_PER_SITE = 1     # series opened per site to count chapters
STOP_AFTER = 3          # stop searching once this many sites have a match (0 = never)
NAV_TIMEOUT = 45_000    # ms per page load
MD_LANG = "en"          # MangaDex: only count chapters translated into this language

# Tried (in this order) when a site has no "search" entry, and by --probe.
GENERIC_SEARCH = [
    "/?s={q}&post_type=wp-manga",      # Madara (WordPress) sites
    "/search?q={q}", "/search?keyword={q}", "/search?title={q}", "/search?query={q}",
    "/search?word={q}", "/search?search={q}", "/search?text={q}", "/search?name={q}",
    "/search/?q={q}", "/search/?search={q}", "/?s={q}", "/search/{q}",
]

_MADARA = {
    "search": ["/?s={q}&post_type=wp-manga"],
    "result_selector": ".c-tabs-item .post-title a",
    "chapter_selector": "li.wp-manga-chapter a",
}

# ---- per-site search configs (add / fix sites here) -------------------------
# Everything except status is a best guess until the site has been run once.
SEARCH: dict[str, dict] = {
    "mangadex.org": {"handler": "mangadex", "status": "guess"},
    "asurascans.com": {"status": "working", "search": ["/browse/comics?search={q}"]},
    # the series page only renders ~9 rows of a virtual list (and embeds 20 chapters); the full
    # list comes from this JSON endpoint ({id} = last part of the series URL)
    "atsu.moe": {"status": "working", "search": ["/explore?search={q}"],
                 "chapters_api": {"url": "/api/manga/allChapters?mangaId={id}",
                                  "chapter_url": "/read/{id}/{cid}"}},
    "bato1.co.uk": {"status": "working", "search": ["/filter?keyword={q}"]},
    "coffeemanga.net": {"status": "wokring", "search": ["/search?q={q}"]},   # not Madara any more
    # DISABLED for now: a "verify you're human" popup blocks the chapter list (see --debug).
    # Skipped unless named (--sites comix). Remove "disabled" once it is sorted out.
    # The chapter list is 20 rows per page with a pager (one row per scanlation group, so a
    # chapter can appear several times); next_selector makes it click through every page.
    "comix.to": {"status": "blocked", "disabled": True,
                 "search": ["/browse?q={q}&sort=relevance%3Adesc"],
                 "chapter_selector": "li.mchap-item a.mchap-row__primary",
                 "next_selector": 'button[aria-label="Next page"]',
                 "page_delay": 1500,                          # ms between pages (rate limit)
                 "total_regex": r"of (\d+) items",           # "Showing 1 to 20 of 394 items"
                 "challenge_selector": "div.wafcap"},         # "Verify you're human" popup
    "fanfox.net": {"status": "guess", "search": ["/search?title={q}"],
                   "chapter_selector": "#chapterlist a"},
    "m.fanfox.net": {"status": "guess", "mirror_of": "fanfox.net",
                     "search": ["/search?title={q}"]},
    "mangaball.com": {"status": "guess", "search": ["/search-advanced?search_input={q}", "/?s={q}"]},
    "mangacherri.com": {"status": "guess", "search": ["/search?q={q}", "/search?keyword={q}"]},
    "mangadot.net": {"status": "guess", "search": ["/search?q={q}", "/search?keyword={q}"]},
    "mangafire.to": {"status": "guess", "search": ["/filter?keyword={q}"]},
    "mangago.me": {"status": "guess", "host": "www.mangago.me",
                   "search": ["/r/l_search/?name={q}"],
                   "chapter_selector": "#chapter_table a",
                   "number_from": "text"},            # hrefs hold a chapter ID, not the number
    "mangahere.cc": {"status": "guess", "host": "www.mangahere.cc",
                     "search": ["/search?title={q}"], "chapter_selector": "#chapterlist a"},
    "mangakatana.com": {"status": "guess", "search": ["/?search={q}&search_by=book_name"],
                        "chapter_selector": "div.chapters a"},   # may redirect straight to the series
    "mangaplus.shueisha.co.jp": {"status": "guess", "search": ["/search_result?keyword={q}"],
                                 "bare_numbers": True},
    "mgeko.cc": {"status": "guess", "host": "www.mgeko.cc", "search": ["/search/?search={q}"],
                 "chapters_url": (r"/?$", "/all-chapters/")},
    "weebcentral.com": {"status": "guess", "search": ["/search?text={q}"],
                        "chapters_url": (r"^(https?://[^/]+/series/[^/]+)/.*$", r"\1/full-chapter-list")},
    "zazamanga.com": {"status": "guess", "host": "www.zazamanga.com", **_MADARA},
}
DEFAULT_CFG: dict = {"status": "guess"}


def site_cfg(domain: str) -> dict:
    return SEARCH.get(domain, DEFAULT_CFG)


# ---- in-page JavaScript -----------------------------------------------------
# Every link on the page with the text that might name a series (own text, title,
# aria-label, <img alt>, a heading inside it). nav = inside header/nav/footer.
JS_LINKS = r"""
(sel) => [...document.querySelectorAll(sel || 'a[href]')]
  .filter(a => a.href && a.href.startsWith('http'))
  .map(a => {
    const img = a.querySelector('img');
    const h = a.querySelector('h1,h2,h3,h4,h5,.title,[class*=title]');
    const clean = (s) => (s || '').replace(/\s+/g, ' ').trim().slice(0, 200);
    return {
      href: a.href,
      texts: [clean(a.textContent), clean(a.title), clean(a.getAttribute('aria-label')),
              img ? clean(img.alt) : '', h ? clean(h.textContent) : ''].filter(Boolean),
      nav: !!a.closest('header, nav, footer'),
    };
  })
"""

# Links on a series page, each with a "signature" of its ancestors (levels 2-4) so the
# chapter list can be told apart from sidebars: chapter links share a signature.
JS_CHAPTER_LINKS = r"""
(sel) => {
  const nm = (e) => e.tagName.toLowerCase() + (typeof e.className === 'string' && e.className.trim()
    ? '.' + e.className.trim().split(/\s+/).filter(c => !/\d/.test(c)).slice(0, 2).join('.') : '');
  return [...document.querySelectorAll(sel || 'a[href]')]
    .filter(a => a.href && a.href.startsWith('http'))
    .map(a => {
      const anc = []; let p = a.parentElement;
      for (let i = 0; i < 4 && p; i++, p = p.parentElement) anc.push(p);
      return {href: a.href, text: (a.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 120),
              sig: anc.slice(1).map(nm).join(' < ')};
    });
}
"""

# Clicks "Show all chapters" / "Load more" style buttons (never real links, which would
# navigate away) and scrolls to the bottom so lazy lists render. Returns clicks made.
JS_EXPAND = r"""
() => {
  const re = /^(show|view|see|load|read)\s+(all|more)(\s+chapters?)?$|(all|more)\s+chapters|^expand/i;
  let n = 0;
  for (const el of document.querySelectorAll('button, a, [role=button], summary, div[class*=cursor]')) {
    const t = (el.textContent || '').trim();
    if (t.length > 40 || !re.test(t)) continue;
    const href = el.getAttribute('href');
    if (href && href !== '#' && !href.startsWith('javascript')) continue;
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) { el.click(); n++; }
  }
  window.scrollTo(0, document.body.scrollHeight);
  return n;
}
"""


# ---- data -------------------------------------------------------------------
@dataclass
class Chapter:
    num: str                      # "12", "12.5"
    value: float
    url: str
    text: str = ""
    span: tuple | None = None     # where the number sits inside url (None = came from text)


@dataclass
class Series:
    title: str
    url: str
    score: float
    chapters: list[Chapter] = field(default_factory=list)
    fetched: bool = False         # chapters were looked up (only the top N series are)
    note: str = ""                # warning about the chapter list (incomplete, gaps, ...)


@dataclass
class SiteResult:
    domain: str
    status: str = "guess"
    series: list[Series] = field(default_factory=list)
    search_url: str = ""
    error: str = ""
    seconds: float = 0.0


class Dbg:
    """Collects a debug report for one site; written to debug/debug_search_<tag>.txt if enabled."""

    def __init__(self, on: bool, tag: str):
        self.on, self.tag, self.lines = on, tag, []
        self.warning = ""             # shown in the report next to the site (always, not only --debug)

    def log(self, *a) -> None:
        self.lines.append(" ".join(str(x) for x in a))

    def snap(self, page, name: str) -> None:
        if not self.on:
            return
        try:
            DEBUG_DIR.mkdir(exist_ok=True)
            page.screenshot(path=str(DEBUG_DIR / f"debug_search_{self.tag}_{name}.png"), full_page=False)
            (DEBUG_DIR / f"debug_search_{self.tag}_{name}.html").write_text(page.content(), encoding="utf-8")
        except Exception as e:
            self.log(f"snapshot {name} failed: {e}")

    def save(self) -> None:
        if self.on:
            DEBUG_DIR.mkdir(exist_ok=True)
            (DEBUG_DIR / f"debug_search_{self.tag}.txt").write_text("\n".join(self.lines), encoding="utf-8")
            print(f"  debug files: {DEBUG_DIR}/debug_search_{self.tag}.txt (+ _results/_series .png/.html)",
                  file=sys.stderr)


# ---- matching ---------------------------------------------------------------
def norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", s.lower())).strip()


def score(query: str, text: str) -> float:
    """0-1 how well `text` names the series `query`. Exact = 1; every query word present
    = 0.75-1.0 (shorter text ranks higher, so 'Solo Leveling' beats 'Solo Leveling: Ragnarok');
    otherwise fuzzy ratio scaled by 0.9."""
    q, t = norm(query), norm(text)
    if not q or not t:
        return 0.0
    if q == t:
        return 1.0
    words = set(t.split())
    if all(w in words for w in q.split()):
        return 0.75 + 0.25 * min(1.0, len(q) / len(t))
    return 0.9 * SequenceMatcher(None, q, t).ratio()


SKIP_PATH_RE = re.compile(
    r"/(search|genres?|tags?|authors?|artists?|categor(?:y|ies)|page|login|register|user|"
    r"latest|popular|az-list|bookmarks?|history)(?:/|$|\?)", re.I)
# hrefs that are chapters/readers, not series pages
CHAPTER_HREF_RE = re.compile(
    r"(?<![a-z])(?:chapter|chap|ch|ep|episode)[-_/. ]?\d|/c\d+(?:/|$)|/viewer/|/chapters?/|"
    r"/read/[^/]+/[^/]+/", re.I)


def canon(u: str) -> str:
    p = urlparse(u)
    return urlunparse(p._replace(fragment="", path=p.path.rstrip("/") or "/"))


def same_site(url: str, host: str) -> bool:
    h = urlparse(url).netloc.lower().removeprefix("www.")
    b = host.lower().removeprefix("www.")
    return h == b or h.endswith("." + b) or b.endswith("." + h)


def pick_candidates(raw: list[dict], query: str, host: str, search_url: str, cfg: dict,
                    min_score: float) -> tuple[list[Series], list[tuple]]:
    """Series pages among the links of a results page. Returns (candidates, every scored link)."""
    scoped = bool(cfg.get("result_selector"))
    search_path = urlparse(search_url).path.rstrip("/")
    best: dict[str, tuple[float, str]] = {}
    for r in raw:
        href = canon(r["href"])
        p = urlparse(href)
        if not same_site(href, host) or p.path == "/" or (r.get("nav") and not scoped):
            continue
        if p.path.rstrip("/") == search_path or (not scoped and SKIP_PATH_RE.search(href)):
            continue
        if CHAPTER_HREF_RE.search(href):
            continue
        sc, txt = max(((score(query, t), t) for t in r["texts"]), default=(0.0, ""))
        if href not in best or sc > best[href][0]:
            best[href] = (sc, txt)
    scored = sorted(((sc, txt, href) for href, (sc, txt) in best.items()), reverse=True)
    cands = [Series(title=re.sub(r"\s+", " ", txt)[:90], url=href, score=sc)
             for sc, txt, href in scored if sc >= min_score]
    return cands, scored


# ---- chapters ---------------------------------------------------------------
TEXT_CH = re.compile(r"\b(?:chapter|chap|ch|episode|ep)\b\.?\s*[-:#]?\s*(\d+(?:\.\d+)?)", re.I)
HREF_CH = [
    re.compile(r"(?<![a-z])(?:chapter|chap|ch|episode|ep)[-_/. ]?(\d+(?:[-_.]\d+)?)", re.I),
    re.compile(r"/c(\d+(?:\.\d+)?)(?=/|$|\?|\.)", re.I),
]
BARE_NUM = re.compile(r"^#?\s*(\d+(?:\.\d+)?)$")


def norm_num(s: str) -> str:
    whole, _, frac = re.sub(r"[-_]", ".", s).partition(".")
    whole = whole.lstrip("0") or "0"
    return f"{whole}.{frac}" if frac else whole


def chapter_number(href: str, text: str, cfg: dict) -> tuple[str | None, tuple | None]:
    """(number, span of the number inside href or None). Text first (hrefs can hold IDs)."""
    nf = cfg.get("number_from")
    tnum = None
    if nf != "href":
        m = TEXT_CH.search(text) or (BARE_NUM.match(text.strip()) if cfg.get("bare_numbers") else None)
        if m:
            tnum = norm_num(m.group(1))
    hnum = hspan = None
    if nf != "text":
        path = urlparse(href).path
        off = href.find(path) if path else 0
        for rx in HREF_CH:
            m = rx.search(path)
            if m:
                hnum, hspan = norm_num(m.group(1)), (off + m.start(1), off + m.end(1))
                break
    # Text can run into the next element ("Chapter 204" + "1 hour ago" -> 2041, asurascans):
    # when the href number is a prefix of the text number, the href is the real one.
    if tnum is not None and not (hnum and tnum != hnum and tnum.startswith(hnum)):
        return tnum, None
    if hnum is not None:
        return hnum, hspan
    return None, None


def parse_chapters(raw: list[dict], cfg: dict) -> tuple[list[Chapter], list[str]]:
    """Pick the chapter list out of a series page's links. Returns (chapters, debug lines)."""
    groups: dict[str, list[tuple]] = defaultdict(list)
    for r in raw:
        num, span = chapter_number(r["href"], r["text"], cfg)
        if num is not None:
            groups[r["sig"]].append((num, r, span))
    notes = []
    for sig, g in sorted(groups.items(), key=lambda kv: -len({i[0] for i in kv[1]}))[:8]:
        nums = sorted({float(i[0]) for i in g})
        notes.append(f"  group: {len(nums)} distinct / {len(g)} links, "
                     f"range {nums[0]:g}-{nums[-1]:g}  sig={sig or '(none)'}")
        notes.append(f"      first: {g[0][0]} {g[0][1]['text']!r} {g[0][1]['href']}")
        notes.append(f"      last : {g[-1][0]} {g[-1][1]['text']!r} {g[-1][1]['href']}")
    if not groups:
        return [], notes + ["  no chapter-looking links found"]
    if cfg.get("chapter_selector"):       # selector already scoped the links
        chosen = [i for g in groups.values() for i in g]
    else:
        chosen = max(groups.values(), key=lambda g: len({i[0] for i in g}))
    out: dict[str, Chapter] = {}
    for num, r, span in chosen:
        out.setdefault(num, Chapter(num, float(num), r["href"], r["text"], span))
    return sorted(out.values(), key=lambda c: c.value), notes


def infer_template(chapters: list[Chapter]) -> tuple[str, int] | None:
    """URL pattern like https://x/manga/y/chapter-{n} when the number is in the URL."""
    c = Counter(ch.url[:ch.span[0]] + "{n}" + ch.url[ch.span[1]:] for ch in chapters if ch.span)
    if not c:
        return None
    tpl, n = c.most_common(1)[0]
    return tpl, n


# ---- browser helpers --------------------------------------------------------
def ev(page, js: str, arg=None):
    """page.evaluate that survives a redirect/navigation happening mid-call."""
    for attempt in range(3):
        try:
            return page.evaluate(js, arg)
        except Exception:
            if attempt == 2:
                raise
            page.wait_for_timeout(1500)


def load(page, url: str, headed: bool, wait_for: str | None = None) -> None:
    page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
    page.wait_for_timeout(1500)
    wait_for_cloudflare(page, headed)
    if wait_for:
        try:
            page.wait_for_selector(wait_for, timeout=8000)
        except Exception:
            pass
    else:
        try:
            page.wait_for_load_state("networkidle", timeout=6000)
        except Exception:
            pass


def search_candidates(page, url: str, host: str, cfg: dict, query: str, args, dbg: Dbg):
    """Load one search URL and return (final_url, candidates, link_count, page_title)."""
    load(page, url, args.headed, cfg.get("result_wait"))
    sel = cfg.get("result_selector")
    raw = ev(page, JS_LINKS, sel)
    cands, scored = pick_candidates(raw, query, host, url, cfg, args.min_score)
    if not cands:                      # JS-rendered results may still be arriving
        page.wait_for_timeout(3000)
        raw = ev(page, JS_LINKS, sel)
        cands, scored = pick_candidates(raw, query, host, url, cfg, args.min_score)
    title = page.title()
    dbg.log(f"search url : {url}", f"final url  : {page.url}", f"page title : {title}",
            f"links on page: {len(raw)}  candidates >= {args.min_score}: {len(cands)}",
            "top scored links (score | text | href):")
    for sc, txt, href in scored[:25]:
        dbg.log(f"  {sc:.2f} | {txt[:60]!r} | {href}")
    dbg.snap(page, "results")
    return page.url, cands, len(raw), title


def direct_series(page, cfg: dict, query: str, args, dbg: Dbg) -> Series | None:
    """Some sites jump straight to the series when there is one match (mangakatana)."""
    chapters, _ = parse_chapters(ev(page, JS_CHAPTER_LINKS, cfg.get("chapter_selector")), cfg)
    sc = score(query, page.title())
    dbg.log(f"landed on a page with {len(chapters)} chapter links, title score {sc:.2f}")
    if len(chapters) >= 3 and sc >= args.min_score:
        return Series(title=re.sub(r"\s+", " ", page.title())[:90], url=page.url, score=sc)
    return None


JS_FETCH = """
async (u) => {
  const r = await fetch(u, {credentials: 'same-origin', headers: {accept: 'application/json'}});
  return {status: r.status, text: await r.text()};
}
"""


def _chapter_dicts(node) -> list[dict]:
    """The longest list of {id, number|title} dicts anywhere inside a parsed JSON value."""
    best: list[dict] = []
    stack = [node]
    while stack:
        n = stack.pop()
        if isinstance(n, dict):
            stack.extend(n.values())
        elif isinstance(n, list):
            items = [i for i in n if isinstance(i, dict) and i.get("id") is not None
                     and (i.get("number") is not None or i.get("title"))]
            if len(items) > len(best):
                best = items
            stack.extend(i for i in n if isinstance(i, (dict, list)))
    return best


def chapters_from_api(page, url: str, cfg: dict, dbg: Dbg) -> list[Chapter]:
    """Full chapter list from the site's JSON endpoint (cfg["chapters_api"]); [] on failure."""
    api = cfg["chapters_api"]
    p = urlparse(url)
    mid = p.path.rstrip("/").rsplit("/", 1)[-1]
    base = f"{p.scheme}://{p.netloc}"
    call = base + api["url"].replace("{id}", mid)
    try:
        resp = ev(page, JS_FETCH, call)
        dbg.log(f"chapters api: {call} -> HTTP {resp['status']}, {len(resp['text'])} bytes",
                f"  starts: {resp['text'][:300]!r}")
        items = _chapter_dicts(json.loads(resp["text"]))
    except Exception as e:
        dbg.log(f"chapters api failed: {type(e).__name__}: {e}")
        return []
    out: dict[str, Chapter] = {}
    for it in items:
        num = it.get("number")
        if isinstance(num, float) and num.is_integer():
            num = int(num)
        if num is None:
            m = TEXT_CH.search(str(it.get("title", "")))
            num = m.group(1) if m else None
        if num is None:
            continue
        try:
            n = norm_num(str(num))
            val = float(n)
        except ValueError:
            continue
        curl = base + api["chapter_url"].replace("{id}", mid).replace("{cid}", str(it["id"]))
        out.setdefault(n, Chapter(n, val, curl, str(it.get("title", ""))))
    dbg.log(f"chapters api: {len(items)} entries -> {len(out)} distinct chapter numbers")
    return sorted(out.values(), key=lambda c: c.value)


def challenge_up(page, cfg: dict) -> bool:
    sel = cfg.get("challenge_selector")
    try:
        return bool(sel) and page.locator(sel).count() > 0
    except Exception:
        return False


def solve_challenge(page, cfg: dict, headed: bool, dbg: Dbg) -> bool:
    """A 'verify you're human' popup is up. Headed: wait for the person to solve it. True if gone."""
    if not headed:
        return False
    print("  security check on the page: solve it in the browser window "
          "(waiting up to 5 minutes) ...", file=sys.stderr, flush=True)
    try:
        page.bring_to_front()
        page.locator(cfg["challenge_selector"]).first.scroll_into_view_if_needed(timeout=2000)
    except Exception:
        pass
    t0 = time.time()
    while challenge_up(page, cfg) and time.time() - t0 < 300:
        page.wait_for_timeout(1000)
    gone = not challenge_up(page, cfg)
    dbg.log("security check " + ("solved" if gone else "still up after 5 minutes"))
    if gone:
        page.wait_for_timeout(1500)
    return gone


def collect_pages(page, cfg: dict, dbg: Dbg, headed: bool = False, max_pages: int = 300) -> list[dict]:
    """Chapter links from every page of a paged chapter list: read the page, click the "next"
    button (cfg["next_selector"]), wait for the links to change, repeat."""
    sel = cfg.get("chapter_selector")
    hrefs = lambda: tuple(l["href"] for l in ev(page, JS_CHAPTER_LINKS, sel))

    def wait_change(key, secs: float) -> bool:
        for _ in range(int(secs * 4)):
            page.wait_for_timeout(250)
            if hrefs() != key:
                return True
        return False

    def click_next() -> bool | None:
        """True = clicked, False = no usable button (last page), None = click failed."""
        try:
            nxt = page.locator(cfg["next_selector"]).first
            if nxt.count() == 0:
                return False
            # click from inside the page: a real mouse click can be blocked by a sticky header or
            # overlay sitting on top of the pager (comix.to), which shows up as a click timeout
            return bool(nxt.evaluate("""e => {
                if (e.disabled || e.getAttribute('aria-disabled') === 'true') return false;
                e.scrollIntoView({block: 'center'}); e.click(); return true; }""", timeout=3000))
        except Exception as e:
            dbg.log(f"next click failed: {type(e).__name__}: {str(e).splitlines()[0][:120]}")
            return None

    blocked = ("a security check is blocking the chapter list; re-run with --headed "
               "(solve it once, add --profile cf_profile to keep the session)")
    # The popup can already be up when the page loads (the list is fetched after it), and the
    # list renders a moment later: handle the popup, then wait for the first rows to appear.
    for _ in range(48):
        if challenge_up(page, cfg) and not solve_challenge(page, cfg, headed, dbg):
            dbg.warning = blocked
            dbg.log(blocked)
            return []
        if ev(page, JS_CHAPTER_LINKS, sel):
            break
        page.wait_for_timeout(250)
    seen: set[str] = set()
    raw: list[dict] = []
    total = None
    if cfg.get("total_regex"):
        m = re.search(cfg["total_regex"], ev(page, "() => document.body.innerText") or "")
        total = int(m.group(1)) if m else None
        dbg.log(f"list total from page text: {total}")
    stopped = ""
    for n in range(1, max_pages + 1):
        links = ev(page, JS_CHAPTER_LINKS, sel)
        key = tuple(l["href"] for l in links)
        new = [l for l in links if l["href"] not in seen]
        seen.update(l["href"] for l in new)
        raw += new
        dbg.log(f"list page {n}: {len(links)} links, {len(new)} new")
        if not new:
            break
        if cfg.get("page_delay"):
            page.wait_for_timeout(cfg["page_delay"])
        if total and len(raw) >= total:
            break
        clicked = click_next()
        if clicked is not True:
            break
        if wait_change(key, 6):
            continue
        # the next page never came: a security popup, or just slow
        if challenge_up(page, cfg):
            if solve_challenge(page, cfg, headed, dbg):
                if wait_change(key, 8) or (click_next() is True and wait_change(key, 8)):
                    continue
                stopped = f"list stopped after page {n} even after the security check"
            else:
                stopped = (f"a security check popped up after list page {n} and the run is headless; "
                           f"re-run with --headed (solve it, add --profile cf_profile to keep the session)")
        else:
            stopped = f"list page {n + 1} did not load after clicking next"
        dbg.log(stopped)
        break
    if total and len(raw) < total:
        dbg.warning = (f"read {len(raw)} of {total} list rows"
                       + (f": {stopped}" if stopped else ""))
    elif stopped:
        dbg.warning = stopped
    return raw


def get_chapters(page, url: str, cfg: dict, args, dbg: Dbg) -> list[Chapter]:
    cu = cfg.get("chapters_url")
    target = re.sub(cu[0], cu[1], url) if cu else url
    dbg.log("", f"== series page: {target}")
    load(page, target, args.headed, cfg.get("series_wait"))
    for _ in range(3):                 # expand "show all chapters" style lists
        n = ev(page, JS_EXPAND)
        dbg.log(f"expand clicks: {n}")
        if not n:
            break
        page.wait_for_timeout(1200)
    page.wait_for_timeout(500)
    if args.debug:
        dbg.snap(page, "series")          # after expanding; re-snapped below if links are read
    if cfg.get("chapters_api"):
        chapters = chapters_from_api(page, page.url, cfg, dbg)
        if chapters:
            dbg.snap(page, "series")
            return chapters
        dbg.log("falling back to the chapter links on the page")
    if cfg.get("next_selector"):
        raw = collect_pages(page, cfg, dbg, args.headed)
    else:
        raw = ev(page, JS_CHAPTER_LINKS, cfg.get("chapter_selector"))
    chapters, notes = parse_chapters(raw, cfg)
    dbg.log(f"links on page: {len(raw)}  chapters chosen: {len(chapters)}", *notes)
    tpl = infer_template(chapters)
    if tpl:
        dbg.log(f"url pattern: {tpl[0]}  ({tpl[1]}/{len(chapters)} chapters)")
    dbg.snap(page, "series")
    return chapters


# ---- sites ------------------------------------------------------------------
def search_browser(ctx, domain: str, cfg: dict, query: str, args, dbg: Dbg) -> tuple[list[Series], str]:
    page = ctx.new_page()
    try:
        host = cfg.get("host", domain)
        cands, used, last_err = [], "", None
        for tpl in cfg.get("search") or GENERIC_SEARCH:
            url = tpl if tpl.startswith("http") else f"https://{host}{tpl}"
            url = url.replace("{q}", quote_plus(query))
            try:
                final, cands, _, _ = search_candidates(page, url, host, cfg, query, args, dbg)
            except Exception as e:
                last_err = e
                dbg.log(f"search url {url} failed: {e}")
                continue
            if not cands:
                strip = lambda u: urlparse(u)._replace(query="", fragment="").geturl().rstrip("/")
                if strip(final) != strip(url):         # redirected: maybe straight to the series
                    d = direct_series(page, cfg, query, args, dbg)
                    cands = [d] if d else []
            if cands:
                used = url
                break
        if not cands and last_err:
            raise last_err
        cands = cands[:args.max_results]
        for s in cands[:args.series_per_site]:
            s.chapters, s.fetched = get_chapters(page, s.url, cfg, args, dbg), True
            s.note = dbg.warning
        return cands, used
    finally:
        page.close()


def search_mangadex(query: str, args, dbg: Dbg) -> tuple[list[Series], str]:
    url = f"{MD_API}/manga?title={quote(query)}&limit=10&order%5Brelevance%5D=desc"
    dbg.log(f"api: {url}")
    found = []
    for m in _api_json(url)["data"]:
        attrs = m["attributes"]
        names = list(attrs["title"].values()) + [v for alt in attrs.get("altTitles", [])
                                                  for v in alt.values()]
        title = attrs["title"].get("en") or next(iter(attrs["title"].values()), "?")
        sc = max((score(query, n) for n in names), default=0.0)
        dbg.log(f"  {sc:.2f} | {title} | {m['id']}")
        if sc >= args.min_score:
            found.append(Series(title=title, url=f"https://mangadex.org/title/{m['id']}", score=sc))
    found.sort(key=lambda s: -s.score)
    found = found[:args.max_results]
    for s in found[:args.series_per_site]:
        sid = s.url.rsplit("/", 1)[-1]
        agg = _api_json(f"{MD_API}/manga/{sid}/aggregate?translatedLanguage%5B%5D={MD_LANG}")
        vols = agg.get("volumes", {})
        chapters = {}
        for vol in (vols.values() if isinstance(vols, dict) else vols):   # dict, or list if keys are 0..n
            chs = vol.get("chapters", {})
            for ch in (chs.values() if isinstance(chs, dict) else chs):
                num = ch.get("chapter")
                if num and num != "none":
                    n = norm_num(num)
                    chapters.setdefault(n, Chapter(n, float(n), f"https://mangadex.org/chapter/{ch['id']}"))
        s.chapters, s.fetched = sorted(chapters.values(), key=lambda c: c.value), True
        dbg.log(f"{s.title}: {len(s.chapters)} chapters ({MD_LANG})")
        time.sleep(0.3)
    return found, url


def coverage_note(chs: list[Chapter]) -> str:
    """Hint that a chapter list may be incomplete: it doesn't start at 1, or numbers are missing."""
    ints = sorted({int(c.value) for c in chs if c.value >= 1})
    if not ints:
        return ""
    parts = []
    if ints[0] > 1:
        parts.append(f"list starts at chapter {ints[0]}")
    gaps, prev = [], ints[0]
    for n in ints[1:]:
        if n > prev + 1:
            gaps.append(f"{prev + 1}" if n == prev + 2 else f"{prev + 1}-{n - 1}")
        prev = n
    if gaps:
        parts.append("no chapter numbered " + ", ".join(gaps[:6]) + (" ..." if len(gaps) > 6 else ""))
    return "; ".join(parts)


def run_site(ctx, domain: str, query: str, args) -> SiteResult:
    cfg = site_cfg(domain)
    res = SiteResult(domain, cfg.get("status", "guess"))
    dbg = Dbg(args.debug, site_tag("https://" + domain))
    t0 = time.time()
    try:
        if cfg.get("handler") == "mangadex":
            res.series, res.search_url = search_mangadex(query, args, dbg)
        else:
            res.series, res.search_url = search_browser(ctx, domain, cfg, query, args, dbg)
    except Exception as e:
        first = (str(e).splitlines() or [""])[0]
        res.error = f"{type(e).__name__}: {first}"[:220]
        dbg.log(traceback.format_exc())
    for s in res.series:
        if s.fetched and s.chapters:
            cov = coverage_note(s.chapters)
            s.note = "; ".join(x for x in (s.note, cov) if x)
    res.seconds = time.time() - t0
    dbg.save()
    return res


def probe_site(ctx, domain: str, query: str, args) -> None:
    """Try every known search pattern on one site and say which ones find the series."""
    cfg = site_cfg(domain)
    host = cfg.get("host", domain)
    page = ctx.new_page()
    dbg = Dbg(False, "probe")
    good = []
    print(f"probing {domain} for {query!r}\n")
    for tpl in list(dict.fromkeys((cfg.get("search") or []) + GENERIC_SEARCH)):
        url = f"https://{host}{tpl}".replace("{q}", quote_plus(query))
        try:
            final, cands, nraw, _ = search_candidates(page, url, host, cfg, query, args, dbg)
            best = f"best: {cands[0].title!r} ({cands[0].score:.2f})" if cands else "no match"
            print(f"  {len(cands):>2} matches  {nraw:>4} links  {tpl:<34} {best}")
            if cands:
                good.append(tpl)
        except Exception as e:
            print(f"   error     {tpl:<34} {str(e).splitlines()[0][:70]}")
    page.close()
    print()
    if good:
        print(f'working patterns -> put in SEARCH["{domain}"]: "search": {json.dumps(good[:3])}')
    else:
        print("nothing matched. Open the site's search box by hand, copy the results-page URL and "
              "replace your query with {q}, then add it as \"search\". (Is the series on this site?)")


# ---- report -----------------------------------------------------------------
def rng(chs: list[Chapter]) -> str:
    return f"{chs[0].num}-{chs[-1].num}" if chs else "-"


def best_site(results: list[SiteResult], only: str | None = None) -> SiteResult | None:
    """The site with the most chapters for its top series (ties: confirmed 'working' first).
    `only` restricts to a site whose domain contains that text."""
    pool = [r for r in results if r.series and not r.error and r.series[0].chapters
            and (not only or only.lower() in r.domain)]
    return max(pool, key=lambda r: (len(r.series[0].chapters), r.status == "working"),
               default=None)


def write_urls(results: list[SiteResult], path: str, only: str | None = None) -> Path | None:
    """Write the best site's chapter links, one per line in chapter order, in the format
    `manga_dl.py --list` reads ('#' lines are comments). Returns None if there is nothing."""
    r = best_site(results, only)
    if r is None:
        return None
    s = r.series[0]
    lines = [f"# {s.title}",
             f"# {len(s.chapters)} chapters ({rng(s.chapters)}) from {r.domain}",
             f"# series page: {s.url}"]
    others = [f"{o.domain} ({len(o.series[0].chapters)})" for o in results
              if o is not r and o.series and not o.error and o.series[0].chapters]
    if others:
        lines.append("# other sites with chapters: " + ", ".join(others))
    lines += [c.url for c in s.chapters]
    p = Path(path)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def print_report(results: list[SiteResult], query: str, args) -> None:
    hits = [r for r in results if r.series and not r.error]
    none = [r for r in results if not r.series and not r.error]
    errs = [r for r in results if r.error]
    hits.sort(key=lambda r: -(len(r.series[0].chapters) if r.series[0].fetched else 0))
    print(f"\nResults for {query!r}  ({len(hits)} of {len(results)} sites searched have it)\n")
    if hits:
        print(f"  {'CHAPTERS':>8}  {'RANGE':<12} {'SITE':<26} {'MATCH'}")
        for r in hits:
            s = r.series[0]
            flag = "" if r.status == "working" else f"  [{r.status}]"
            print(f"  {len(s.chapters):>8}  {rng(s.chapters):<12} {r.domain:<26} "
                  f"{s.title} ({s.score:.2f}){flag}")
            if s.fetched and not s.chapters:
                print(f"{'':>13}series found but no chapter links read: {s.url}")
            if s.note:
                print(f"{'':>13}! {s.note}")
            for o in r.series[1:]:
                print(f"{'':>13}also matched: {o.title} ({o.score:.2f}) {o.url}")
    if none:
        print("\nNot found on: " + ", ".join(r.domain for r in none))
    if errs:
        print("\nErrors:")
        for r in errs:
            print(f"  {r.domain}: {r.error}")
    if any(r.status != "working" for r in results):
        print("\n[guess] = search config not confirmed yet. For a site that missed or looks wrong:\n"
              "  python manga_search.py \"<series that exists there>\" --sites SITE --debug   (or --probe)")
    if args.links:
        for r in hits:
            s = r.series[0]
            if not s.chapters:
                continue
            print(f"\n== {r.domain} - {s.title}\nseries: {s.url}")
            tpl = infer_template(s.chapters)
            if tpl:
                print(f"url pattern: {tpl[0]}   ({tpl[1]} of {len(s.chapters)} chapters follow it)")
            for c in s.chapters:
                print(f"  {c.num:>7}  {c.url}")


def to_json(results: list[SiteResult]) -> list[dict]:
    out = []
    for r in results:
        out.append({
            "domain": r.domain, "status": r.status, "error": r.error, "search_url": r.search_url,
            "series": [{
                "title": s.title, "url": s.url, "score": round(s.score, 3), "fetched": s.fetched,
                "chapter_count": len(s.chapters), "note": s.note,
                "chapters": [{"number": c.num, "url": c.url} for c in s.chapters],
            } for s in r.series],
        })
    return out


# ---- driver -----------------------------------------------------------------
def select_sites(names: str | None, include_mirrors: bool) -> list[str]:
    known = [row["domain"] for row in supported_sites()]
    if names:
        wanted = [n.strip().lower() for n in names.split(",") if n.strip()]
        chosen = [d for d in known if any(w in d for w in wanted)]
        # allow sites that aren't in manga_dl yet but are in SEARCH or given as full domains
        chosen += [w for w in wanted if "." in w and w not in chosen and not any(w in d for d in known)]
        return chosen
    return [d for d in known
            if not site_cfg(d).get("disabled")
            and (include_mirrors or not site_cfg(d).get("mirror_of"))]


def open_browser(pw, args):
    # Headed: use the window's real size. manga_dl's 3000px-tall viewport is for scrolling
    # readers; in a visible window it pushes centred popups (security checks) far below the
    # screen where they can't be seen or clicked.
    view = {"no_viewport": True} if args.headed else {"viewport": VIEWPORT}
    if args.profile:
        ctx = pw.chromium.launch_persistent_context(
            str(args.profile), headless=not args.headed, user_agent=UA, args=BROWSER_ARGS, **view)
        browser = None
    else:
        browser = pw.chromium.launch(headless=not args.headed, args=BROWSER_ARGS)
        ctx = browser.new_context(user_agent=UA, **view)
    ctx.add_init_script(HIDE_WEBDRIVER)
    return browser, ctx


def search_all(query: str, sites: list[str] | None = None, *, headed: bool = False,
               debug: bool = False, profile: str | None = None, min_score: float = MIN_SCORE,
               max_results: int = MAX_RESULTS, series_per_site: int = SERIES_PER_SITE,
               include_mirrors: bool = False, links: bool = False,
               stop_after: int = STOP_AFTER) -> list[SiteResult]:
    """Search every (or the given) supported site; returns one SiteResult per site.
    Stops early once `stop_after` sites have a match (0 = search them all), so the list can
    be shorter than the number of sites."""
    args = argparse.Namespace(headed=headed, debug=debug, profile=profile, min_score=min_score,
                              max_results=max_results, series_per_site=series_per_site, links=links)
    known = [row["domain"] for row in supported_sites()]
    if sites and all(s in known for s in sites):      # already exact domains (as main() passes):
        domains = list(sites)                         # don't substring-match m.fanfox.net back in
    else:
        domains = select_sites(",".join(sites) if sites else None, include_mirrors)
    results = []
    with sync_playwright() as pw:
        browser, ctx = open_browser(pw, args)
        try:
            for i, d in enumerate(domains, 1):
                print(f"[{i}/{len(domains)}] {d} ...", file=sys.stderr, flush=True)
                r = run_site(ctx, d, query, args)
                tail = r.error or (f"{len(r.series)} match(es)"
                                   + (f", {len(r.series[0].chapters)} chapters" if r.series and r.series[0].fetched else ""))
                print(f"      {tail}  ({r.seconds:.0f}s)", file=sys.stderr)
                results.append(r)
                found = sum(1 for x in results if x.series and not x.error)
                if stop_after and found >= stop_after and i < len(domains):
                    print(f"      {found} sites have it - stopping "
                          f"({len(domains) - i} not searched; --stop-after 0 searches all)",
                          file=sys.stderr)
                    break
        finally:
            (browser or ctx).close()
    return results


def main() -> None:
    ap = argparse.ArgumentParser(description="Search manga_dl's supported sites for a series")
    ap.add_argument("query", nargs="*", help="series name (prompted if omitted)")
    ap.add_argument("--sites", help="comma list of sites (substring match), default all")
    ap.add_argument("--list-sites", action="store_true", help="show which sites will be searched")
    ap.add_argument("--include-mirrors", action="store_true")
    ap.add_argument("--links", action="store_true", help="print every chapter link found")
    ap.add_argument("--json", metavar="FILE", help="write full results as JSON")
    ap.add_argument("--urls", nargs="?", const="urls.txt", metavar="FILE",
                    help="write the best site's chapter links to FILE (default urls.txt)")
    ap.add_argument("--urls-site", metavar="SITE",
                    help="with --urls: use this site's chapters instead of the best one")
    ap.add_argument("--stop-after", type=int, default=STOP_AFTER, metavar="N",
                    help=f"stop once N sites have a match (default {STOP_AFTER}; 0 = all sites)")
    ap.add_argument("--series-per-site", type=int, default=SERIES_PER_SITE)
    ap.add_argument("--max-results", type=int, default=MAX_RESULTS)
    ap.add_argument("--min-score", type=float, default=MIN_SCORE)
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--profile", metavar="DIR")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--probe", action="store_true",
                    help="with --sites SITE: try every search-URL pattern and report which work")
    args = ap.parse_args()

    domains = select_sites(args.sites, args.include_mirrors)
    if args.list_sites:
        for d in domains:
            cfg = site_cfg(d)
            kind = ("disabled" if cfg.get("disabled") else "api" if cfg.get("handler")
                    else "configured" if cfg.get("search") else "generic")
            print(f"{cfg.get('status', 'guess'):<8} {kind:<11} {d}")
        return
    if not domains:
        sys.exit("No matching sites (see --list-sites).")

    query = " ".join(args.query).strip() or input("Series name: ").strip()
    if not query:
        sys.exit("No series name given.")

    if args.probe:
        if len(domains) != 1:
            sys.exit("--probe needs exactly one site: --sites SITE")
        if site_cfg(domains[0]).get("handler"):
            sys.exit(f"{domains[0]} uses an API; nothing to probe.")
        with sync_playwright() as pw:
            browser, ctx = open_browser(pw, args)
            try:
                probe_site(ctx, domains[0], query, args)
            finally:
                (browser or ctx).close()
        return

    print(f"Searching {len(domains)} site(s) for {query!r} ...", file=sys.stderr)
    results = search_all(query, domains, headed=args.headed, debug=args.debug,
                         profile=args.profile, min_score=args.min_score,
                         max_results=args.max_results, series_per_site=args.series_per_site,
                         include_mirrors=True, links=args.links, stop_after=args.stop_after)
    print_report(results, query, args)
    if args.urls:
        out = write_urls(results, args.urls, args.urls_site)
        if out:
            n = sum(1 for ln in out.read_text(encoding="utf-8").splitlines()
                    if ln and not ln.startswith("#"))
            print(f"\nwrote {n} chapter links to {out}   (download: python manga_dl.py --list {out})")
        else:
            print(f"\nno chapter links found, {args.urls} not written")
    if args.json:
        Path(args.json).write_text(json.dumps(to_json(results), indent=2, ensure_ascii=False) + "\n",
                                   encoding="utf-8")
        print(f"\nwrote {args.json}")
    sys.exit(0 if any(r.series for r in results) else 1)


if __name__ == "__main__":
    main()
