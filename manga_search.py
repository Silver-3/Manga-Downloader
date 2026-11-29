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
                        site). Sites are tried in the order --list-sites shows them: best speed
                        score first (python test_sites.py), untested sites after, alphabetically.
    --urls-site SITE    with --urls: take the links from this site instead of the best one
    --workers N         search N sites at the same time (default 1; mangacli.sh uses 2). Each worker
                        has its own browser; Cloudflare sites that share ~/cf_chrome take turns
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
    result_skip      regex; search results whose URL matches are ignored (atsu.moe: r"/novels?/")
    chapters_url     (regex, replacement) turning the series URL into the full chapter-list URL
    chapter_selector CSS selector for the chapter <a> elements (default: biggest group of
                     links that look like chapters)
    next_selector    CSS selector of the pager's "next page" button, for chapter lists split into
                     pages: it is clicked until it is gone/disabled, collecting links from every
                     page (set chapter_selector too, so the page change can be detected)
    total_distinct   True = total_regex is compared with the number of distinct chapter numbers read (not links), and
                     every page is read only once its rows stop changing (pagers that swap rows in pieces)
    page_delay       ms to wait between pages (sites that rate-limit the pager)
    total_regex      regex with one group matching the list's total row count in the page text
                     ("of 394 items"); lets the report say when fewer rows were read
    challenge_selector  CSS selector of a "verify you're human" popup. With --headed the run waits
                     (up to 5 min) for you to solve it; headless it stops and says so
    series_wait      CSS selector to wait for on the series page
    virtual_list     CSS selector of a windowed ("virtualized") chapter list that only keeps the rows near
                     the viewport in the DOM (mangadot: 49 of 162 rows at a time). The page is scrolled
                     through the list and the rows are collected as they render
    copies           {"card": CSS, "source": CSS, "count_regex", "latest_regex"}: the site lists one title several times (one copy
                     per translator/source). Each result card's source badge is added to the title as [Source], the
                     copies are sorted by the chapter count on their card, and the fullest is the one that is opened
    number_from      "text" or "href": where to read the chapter number (default: text, then href)
    bare_numbers     chapter links whose text is just "12" or "#12" count too
    chapters_api     {"url": "/api/...{id}", "chapter_url": "/read/{id}/{cid}"}: fetch the full chapter
                     list from a JSON endpoint instead of reading links (sites whose page only
                     renders part of the list). {id} = last part of the series URL, {cid} = the
                     chapter's id. Falls back to reading links if the call fails.
    chapter_rows     {"row": CSS, "link": CSS, "label": CSS, "skip_marker": CSS, "skip_count": N, "href_from": (old, new)}: for sites whose
                     chapter rows are not links (mangaplus: only a /comments/<id> icon link per row).
                     The number is read from the row's text, the URL from the row's `link` with
                     href_from applied (/comments/ -> /viewer/); `label` limits which elements
                     the number is read from; the row containing `skip_marker` and the next
                     skip_count-1 rows (the locked "read on the app" rows) are dropped
    mirror_of        domain this site duplicates (skipped everywhere, also for a partial --sites name like
                     "fanfox", unless named in full: --sites m.fanfox.net, or --include-mirrors)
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
import os
import re
import sys
import time
import threading
import traceback
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import quote, quote_plus, urlparse, urlunparse

from playwright.sync_api import sync_playwright

from manga_dl import (BROWSER_ARGS, DEBUG_DIR, HIDE_WEBDRIVER, MD_API, UA, VIEWPORT, _api_json,
                      site_tag, supported_sites, wait_for_cloudflare)
from site_scores import site_score

# ---- tunables ---------------------------------------------------------------
MIN_SCORE = 0.6         # a result's title must score at least this against the query
MAX_RESULTS = 5         # matching series kept per site
SERIES_PER_SITE = 1     # series opened per site to count chapters
STOP_AFTER = 3          # stop searching once this many sites have a match (0 = never)
NAV_TIMEOUT = 45_000    # ms per page load
WORKERS = 1             # sites searched at the same time (--workers N)

# Parallel search output: each worker thread collects its site's progress lines in _TL.buf and they are
# printed together, under that site's header, when the site finishes. While sites run, one live status
# line (stderr is a terminal) shows what each active site is doing.
_TL = threading.local()
_OUT_LOCK = threading.Lock()
_ACTIVE: dict[str, str] = {}
_STATUS_ON = False


def _status_clear() -> None:
    if _STATUS_ON:
        sys.stderr.write("\r\x1b[K")


def _status_draw() -> None:
    if not _STATUS_ON or not _ACTIVE:
        return
    try:
        cols = os.get_terminal_size(sys.stderr.fileno()).columns
    except OSError:
        cols = 100
    txt = "  ..  " + "  |  ".join(f"{d}: {m}" for d, m in _ACTIVE.items())
    sys.stderr.write("\r\x1b[K" + (txt if len(txt) < cols else txt[:cols - 2] + "…"))
    sys.stderr.flush()


def _emit(text: str) -> None:
    """Print a block of lines without being cut into by another worker or the status line."""
    with _OUT_LOCK:
        _status_clear()
        print(text, file=sys.stderr, flush=True)
        _status_draw()


def note(msg: str, t0: float | None = None) -> None:
    """Progress line for the site this thread is searching: kept for its block while sites run in
    parallel, printed at once otherwise."""
    buf = getattr(_TL, "buf", None)
    stamp = f"[{time.time() - t0:3.0f}s] " if t0 else ""
    if buf is None:
        print(f"      {stamp}{msg}", file=sys.stderr, flush=True)
        return
    buf.append(f"      {stamp}{msg}")
    with _OUT_LOCK:
        _ACTIVE[_TL.domain] = msg
        _status_clear()
        _status_draw()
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
    # zazamanga renders rows as <div class="wp-manga-chapter">, not <li> (older Madara themes use <li>)
    "chapter_selector": ".wp-manga-chapter a",
}

# ---- per-site search configs (add / fix sites here) -------------------------
# Everything except status is a best guess until the site has been run once.
SEARCH: dict[str, dict] = {
    "mangadex.org": {"handler": "mangadex", "status": "working"},
    "asurascans.com": {"status": "working", "search": ["/browse/comics?search={q}"]},
    # the series page only renders ~9 rows of a virtual list (and embeds 20 chapters); the full
    # list comes from this JSON endpoint ({id} = last part of the series URL)
    "atsu.moe": {"status": "working", "search": ["/explore?search={q}"],
                 "result_skip": r"/novels?/",     # novels are listed next to manga and have no manga reader
                 "chapters_api": {"url": "/api/manga/allChapters?mangaId={id}",
                                  "chapter_url": "/read/{id}/{cid}"}},
    "bato1.co.uk": {"status": "working", "search": ["/filter?keyword={q}"]},
    "coffeemanga.net": {"status": "working", "search": ["/search?q={q}"]},   # not Madara any more
    # The generic "/search?..." paths have no /en/ and redirect to the homepage, whose "Newly Released"
    # carousel can match by luck. Real search: /en/search?keyword=. Episode rows are li._episodeItem
    # ("Episode 6" in the text); the list is paged 10 per page with numbered links (.paginate a.pg_page).
    # Not confirmed against a real results page yet.
    "webtoons.com": {"status": "working", "search": ["/en/search?keyword={q}"],
                     "chapter_selector": "li._episodeItem a.detail_list_link",
                     "num_selector": ".paginate a.pg_page",
                     "number_from": "text"},
    # comix.to: the chapter list comes from a paged JSON API (20 rows/page); the in-page pager
    # + "verify you're human" popup (wafcap) is only the fallback if the API refuses us.
    # One row per scanlation group, so a chapter can appear several times (first one is kept).
    "comix.to": {"status": "working",
                 "search": ["/browse?q={q}&sort=relevance%3Adesc"],
                 "chapters_api": {
                     "url": "/api/v1/manga/{id}/chapters?page={page}&limit={limit}"
                            "&order%5Bnumber%5D=desc&v=2&w=00010101",
                     "id_regex": r"/title/([^/-]+)",          # /title/l9vj2-the-demon-king... -> l9vj2
                     "limit": 100,                            # falls back to 20 if refused
                     "chapter_url": "/title/{slug}/{cid}-chapter-{num}",
                     "token_param": "_",                      # per-request token: copied from the
                     "page_delay": 600},                      # site's own call if needed
                 "chapter_selector": "li.mchap-item a.mchap-row__primary",
                 "next_selector": 'button[aria-label="Next page"]',
                 "num_selector": "nav.npager button.npager__num",   # fallback: the Next button disappears near the end
                 "page_delay": 1500,
                 "total_regex": r"of (\d+) items",
                 "challenge_selector": "div.wafcap",
                 "launch": True, "profile": "~/cf_chrome",      # run in a self-launched system Chromium
                 "latest": {"card": ".lrow", "chapter": ".lrow__ch"}},   # "CH.58" on each result card
    # toonkotsu.com: GUESS. Cloudflare-protected; URLs look like comix.to / mangafire.to, so it is
    # launched in the system Chromium (profile ~/cf_chrome) like comix.to. Chapter list is generic
    # until a --debug run shows the real selectors (then set chapter_selector / next_selector).
    # Series page lists every scanlation version of a chapter (one row each, ~100 rows/page, 9 pages
    # for Berserk). Rows are <div.chapter-row> with an overlay <a>; the pager has numbered buttons
    # only (no Next), so num_selector does the paging. First version of a chapter is kept.
    "toonkotsu.com": {"status": "working",
                      "search": ["/manga/browse?title={q}&sort=relevance"],
                      "chapter_selector": ".chapter-row > a",
                      "next_selector": 'nav.pagination button[aria-label="Next page"]',   # absent on purpose -> falls to num_selector
                      "num_selector": "nav.pagination button",
                      "total_regex": r"Chapters \((\d+)\)",
                      "number_from": "text",
                      "page_delay": 600,
                      "launch": True, "profile": "~/cf_chrome"},
    # MangaReader (WordPress) theme, search is plain /?s= (no post_type). Results are cards whose link
    # carries the title in title="...". The series page lists chapters in #chapterlist; the link text is
    # "Chapter 26 April 10, 2025", so the number is read from the href (.../<slug>-chapter-26/).
    # Confirmed by a real run.
    "en-thunderscans.com": {"status": "working", "search": ["/?s={q}"],
                            "chapter_selector": "#chapterlist a",
                            "number_from": "href"},
    "fanfox.net": {"status": "working", "search": ["/search?title={q}"],
                   "chapter_selector": "#chapterlist a"},
    # mobile copy of fanfox.net: never searched (its search page finds nothing and it just waits)
    "m.fanfox.net": {"status": "guess", "mirror_of": "fanfox.net"},
    # series page = Next.js; the chapter list is paged (5/page) and rows are only labelled via the
    # flag link's title="Read Ch. 58" (the "Read" button itself has no number)
    "mangaball.com": {"status": "working", "search": ["/search-advanced?search_input={q}", "/?s={q}"],
                      "chapter_selector": 'a[href*="/chapter-detail/"][title^="Read Ch"]',
                      "next_selector": 'button:has-text("Next")',
                      "page_size": {"selector": 'select[title="Per page"]', "value": "20"},
                      "page_delay": 700},
    "mangacherri.com": {"status": "working", "search": ["/search?q={q}"],
                        "chapter_selector": "a.cherri-chapter-row",   # not the "You may also love" cards
                        "number_from": "text"},                        # hrefs are /read/<id>, not numbers
    "mangadot.net": {"status": "working", "search": ["/search?search={q}"],
                     # one row per chapter *version* (several scanlators); the link is an empty overlay
                     # <a data-row-link aria-label="Ch. 6.2: Chapter 6.2 (English, Group)">, and the
                     # /chapter/<id> hrefs are database ids, not chapter numbers
                     "chapter_selector": "a[data-row-link]",
                     "virtual_list": "[data-virtual-list]",   # only ~49 of 162 rows exist at once
                     "number_from": "text"},
    # chapter list is paged (20 rows/page, same nav.npager widget as comix.to); the rows are
    # <a class="title-detail__row-link"> with the number in the text ("Ch. 142Itami is missing")
    "mangafire.to": {"status": "working",
                     "search": ["/browse?keyword={q}&sort=relevance%3Adesc"],
                     "chapter_selector": "a.title-detail__row-link",
                     "next_selector": 'button[aria-label="Next page"]',
                     "num_selector": "nav.npager button.npager__num",   # fallback if Next disappears
                     "page_delay": 600,
                     "number_from": "text2"},     # "Ch. 21" runs into the title: "Ch. 2170 ..."
    "mangago.me": {"status": "working", "host": "www.mangago.me",
                   "search": ["/r/l_search/?name={q}"],
                   "chapter_selector": "#chapter_table a",
                   "number_from": "text"},            # hrefs hold a chapter ID, not the number
    "mangahere.cc": {"status": "guess", "host": "www.mangahere.cc",
                     "search": ["/search?title={q}"], "chapter_selector": "#chapterlist a"},
    "mangakatana.com": {"status": "guess", "search": ["/?search={q}&search_by=book_name"],
                        "chapter_selector": "div.chapters a"},   # may redirect straight to the series
    "mangaplus.shueisha.co.jp": {"status": "working", "search": ["/search_result?keyword={q}"],
                                 "bare_numbers": True,
                                 # rows are <div>s, not links; the only link in a row is the comment icon
                                 # /comments/<id>, and the same id opens /viewer/<id>. Rows inside the
                                 # "Read all chapters on the app!" banner (<a class=...separator>) are the
                                 # locked ones, so they are skipped.
                                 "chapter_rows": {"row": 'div[class*="ChapterListItem-module_chapterListItem"]',
                                                  "link": 'a[href*="/comments/"]',
                                                  "label": 'p[class*="_name_"], p[class*="_title_"]',
                                                  # the "Read all chapters on the app!" banner sits in
                                                  # the first locked row (#007); #034 right after it is
                                                  # locked too (chapters 8-33 are not in the page)
                                                  "skip_marker": 'a[class*="ChapterList-module_separator"]',
                                                  "skip_count": 2,
                                                  "href_from": ("/comments/", "/viewer/")}},
    "mgeko.cc": {"status": "working", "host": "www.mgeko.cc", "search": ["/search/?search={q}"],
                 "chapters_url": (r"/?$", "/all-chapters/")},
    "weebcentral.com": {"status": "working", "search": ["/search?text={q}"],
                        "chapters_url": (r"^(https?://[^/]+/series/[^/]+)/.*$", r"\1/full-chapter-list")},
    "zazamanga.com": {"status": "working", "host": "www.zazamanga.com", **_MADARA},
    # ---- new sites (manganato.gg confirmed; the rest GUESS)
    # manganato.gg / nelomanga.net: the search pages sit behind a Cloudflare Turnstile that keeps
    # re-challenging Playwright's own Chromium, so they run in the self-launched system Chrome
    # (profile ~/cf_chrome) like comix.to / toonkotsu.com. First run: add --headed and tick the box.
    "manganato.gg": {"status": "working", "host": "www.manganato.gg",
                     "search": ["/search/story/{q}", "/search?q={q}"],
                     "chapter_selector": ".chapter-list a",
                     # the page only renders the newest 50 rows; the rest come from
                     # data-api-url="/api/manga/__SLUG__/chapters" (limit=-1 = everything)
                     "chapters_api": {"url": "/api/manga/{id}/chapters?limit=-1&offset=0",
                                      "chapter_url": "/manga/{slug}/chapter-{num}"},
                     "launch": True, "profile": "~/cf_chrome"},
    "nelomanga.net": {"status": "guess", "host": "www.nelomanga.net",
                      "search": ["/search/story/{q}", "/search?q={q}"],
                      "chapter_selector": ".chapter-list a",    # rows link to vegetamanga.com
                      "chapters_api": {"url": "/api/manga/{id}/chapters?limit=-1&offset=0",
                                       "chapter_url": "/manga/{slug}/chapter-{num}"},
                      "launch": True, "profile": "~/cf_chrome"},
    "vegetamanga.com": {"status": "working", "host": "www.vegetamanga.com",       # nelomanga's chapter host
                        "search": ["/search/story/{q}", "/search?q={q}"],
                        "chapter_selector": ".chapter-list a",
                        "chapters_api": {"url": "/api/manga/{id}/chapters?limit=-1&offset=0",
                                         "chapter_url": "/manga/{slug}/chapter-{num}"},
                        "launch": True, "profile": "~/cf_chrome"},
    # kagane.moe: configured from debug files. Cloudflare-protected, so it runs in the shared system Chrome
    # (~/cf_chrome). The same title is listed once per translator/source (Asura Scans, Qi Scans, Tappytoon,
    # Webtoon, Tapas ...), each with its own chapter count: "copies" labels every copy with its source, sorts
    # the fullest one first (that is the one whose chapters are read) and shows the others with their counts.
    # The series page lists 20 chapters per page behind a Next button; its rows are overlay links with no
    # text (aria-label "Read Ch. 350: Farewell"), and the URL holds "chapter-350-<uuid>" (the uuid starts
    # with 01.., which read as 350.01), so the number is taken from the label, not the href.
    "kagane.moe": {"status": "working", "search": ["/search?q={q}"],
                   "copies": {"card": 'article[class*="group/card"]', "source": 'span[title^="Source:"]'},
                   "chapter_selector": 'a[href*="/reader/chapter-"]',
                   "next_selector": 'button[aria-label="Next"]',
                   "number_from": "text",
                   "total_regex": r"(\d+) chapters",
                   "total_distinct": True,      # stop on distinct chapter numbers, not raw link count
                   "page_delay": 400,
                   "launch": True, "profile": "~/cf_chrome"},
    "mangapill.com": {"status": "guess", "search": ["/search?q={q}"],
                      "result_selector": 'a[href^="/manga/"]',
                      "chapter_selector": '#chapters a[href^="/chapters/"]'},
    # Search page confirmed from a debug file: results are <div class="recommend-item"><a href=".../en/<slug>?content_id=N">
    # wrapping only the cover <img alt="<title>"> (the title text sits outside the link, the alt is used).
    # Series page = /en/<slug>?content_id=N; its episode rows are not confirmed yet (the reader page's
    # episode list is <div class="episode-info"><a href="/en/watch/<id>/<ep id>"> with "<n>" + "Episode <n>" in
    # separate spans, hence text2). Series-page selectors are a GUESS until a --debug run of a series.
    "mangatoon.mobi": {"status": "working", "search": ["/en/search?word={q}"],
                       "result_wait": ".recommend-item a",
                       "result_selector": ".recommend-comics .recommend-item a",
                       "series_wait": 'a[href*="/watch/"]',
                       "chapter_selector": 'a[href*="/watch/"]',
                       "number_from": "text2"},
    "drakecomic.net": {"status": "working", "search": ["/series?search={q}"],
                       "result_skip": r"/series/novel/",
                       "result_wait": 'a[href*="/series/"]',
                       "series_wait": 'a[href*="/chapter/"]',
                       "chapter_selector": 'a[href*="/chapter/"]',
                       "number_from": "href"},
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
    // titles in their own element (mangadot: <span data-tl-en>Reincarnator</span>), so the
    // badge / rating / chapter count glued onto the card text don't hurt the match
    const tl = [...a.querySelectorAll('[data-tl-en], [data-tl-show]')].map(e => clean(e.textContent));
    return {
      href: a.href,
      texts: [clean(a.textContent), clean(a.title), clean(a.getAttribute('aria-label')),
              img ? clean(img.alt) : '', h ? clean(h.textContent) : '', ...tl].filter(Boolean),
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
              title: (a.getAttribute('title') || a.getAttribute('aria-label') || '').trim().slice(0, 80),
              // text nodes joined with spaces: "<span>05</span><strong>Chapter 19</strong>" -> "05 Chapter 19"
              text2: (() => { const w = document.createTreeWalker(a, NodeFilter.SHOW_TEXT); const t = [];
                              while (w.nextNode()) t.push(w.currentNode.nodeValue);
                              return t.join(' ').replace(/\\s+/g, ' ').trim().slice(0, 120); })(),
              sig: anc.slice(1).map(nm).join(' < ')};
    });
}
"""

# Chapter rows that are not links themselves (mangaplus). One entry per row, shaped like
# JS_CHAPTER_LINKS entries so parse_chapters can take them.
JS_CHAPTER_ROWS = r"""
(c) => {
  let rows = [...document.querySelectorAll(c.row)];
  if (c.skip_marker) {            // locked rows: the one holding the marker + the next skip_count-1
    const i = rows.findIndex(r => r.querySelector(c.skip_marker));
    if (i >= 0) rows = rows.filter((r, j) => j < i || j >= i + (c.skip_count || 1));
  }
  return rows.map(r => {
    const a = r.querySelector(c.link);
    if (!a || !a.href) return null;
    // only the label elements (not the comment count: "Chapter 31" + "31" would read as 3131)
    const text = (c.label ? [...r.querySelectorAll(c.label)].map(e => e.textContent) : [r.textContent])
      .join(' ').replace(/\s+/g, ' ').trim().slice(0, 120);
    return {href: a.href, text: text, title: '', text2: text, sig: 'rows'};
  }).filter(Boolean);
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
    latest: str = ""              # latest chapter shown on the search listing (fallback when the list is blocked)
    count: int = 0                # chapter count shown on the search listing (sites with several copies of a title)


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

    def __init__(self, on: bool, tag: str, timeout: float = 0):
        self.on, self.tag, self.lines = on, tag, []
        self.warning = ""             # shown in the report next to the site (always, not only --debug)
        self.t0 = time.time()
        self.deadline = self.t0 + timeout if timeout else 0

    def say(self, msg: str) -> None:
        """Progress line, always shown (stderr) and also kept in the debug log."""
        self.log(msg)
        note(msg, self.t0)

    def expired(self) -> bool:
        return bool(self.deadline) and time.time() > self.deadline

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
        if cfg.get("result_skip") and re.search(cfg["result_skip"], href):
            continue                       # e.g. atsu.moe /novel/ pages: light novels, not manga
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
    # number_from "text2": the number and the title are separate elements with no space between
    # them in textContent ("Ch. 21" + "70 years later" -> "Ch. 2170"), so read the text nodes
    # joined with spaces instead (mangafire)
    spaced = cfg.get("number_from") == "text2"
    ncfg = {**cfg, "number_from": "text"} if spaced else cfg
    for r in raw:
        num, span = chapter_number(r["href"], (r.get("text2") if spaced and r.get("text2") else r["text"]), ncfg)
        if num is None and r.get("title"):       # icon-only links: number lives in title="Read Ch. 58"
            num, span = chapter_number(r["href"], r["title"], cfg)
        if num is None and r.get("text2") and r["text2"] != r["text"]:   # text nodes run together
            num, span = chapter_number(r["href"], r["text2"], cfg)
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
    dupes: dict[str, int] = {}
    for num, r, span in chosen:
        if num in out:
            dupes[num] = dupes.get(num, 1) + 1
        out.setdefault(num, Chapter(num, float(num), r["href"], r["text"], span))
    if dupes:       # several rows with the same number: only the first is kept
        notes.append("  duplicate chapter numbers (first kept): "
                     + ", ".join(f"{n} x{c}" for n, c in sorted(dupes.items(), key=lambda kv: float(kv[0]))))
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


JS_LATEST = r"""
(cfg) => {
  const out = {};
  for (const card of document.querySelectorAll(cfg.card)) {
    const a = card.querySelector('a[href]'), ch = card.querySelector(cfg.chapter);
    if (a && ch) out[new URL(a.href, location.href).pathname.replace(/\/$/, '')] = ch.textContent.trim();
  }
  return out;
}
"""


# Search cards of a site that lists the same title several times (one copy per translator / source):
# card text (chapter count, latest chapter) and the source badge, keyed by the series path.
JS_COPIES = r"""
(c) => {
  const out = {};
  for (const card of document.querySelectorAll(c.card)) {
    const a = card.querySelector('a[href*="/series/"]');
    if (!a) continue;
    const src = c.source ? card.querySelector(c.source) : null;
    out[new URL(a.href, location.href).pathname.replace(/\/$/, '')] = {
      text: (card.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 400),
      source: src ? (src.getAttribute('title') || src.textContent || '').replace(/^Source:\s*/i, '').trim() : ''};
  }
  return out;
}
"""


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
    if cfg.get("latest") and cands:    # remember "latest chapter" from the result cards
        try:
            m = ev(page, JS_LATEST, cfg["latest"]) or {}
            for c in cands:
                path = urlparse(c.url).path.rstrip("/")
                t = m.get(path, "")
                c.latest = (re.search(r"(\d+(?:\.\d+)?)", t) or [None, ""])[1]
            dbg.log("latest chapter per listing: " + ", ".join(f"{c.title[:30]}={c.latest or '?'}" for c in cands[:5]))
        except Exception as e:
            dbg.log(f"latest-chapter read failed: {type(e).__name__}")
    if cfg.get("copies") and cands:    # same title once per translator/source: label each copy, fullest first
        cc = cfg["copies"]
        try:
            m = ev(page, JS_COPIES, cc) or {}
            cnt_rx = re.compile(cc.get("count_regex", r"(\d+)\s*ch\b"), re.I)
            late_rx = re.compile(cc.get("latest_regex", r"\bCh\.\s*(\d+(?:\.\d+)?)"))
            for c in cands:
                d = m.get(urlparse(c.url).path.rstrip("/"), {})
                mc, ml = cnt_rx.search(d.get("text", "")), late_rx.search(d.get("text", ""))
                c.count = int(mc.group(1)) if mc else 0
                c.latest = ml.group(1) if ml else c.latest
                if d.get("source"):
                    c.title = f"{c.title} [{d['source']}]"
            cands.sort(key=lambda c: (-c.count, -c.score))     # stable: ties keep the site's order
            dbg.log("copies (most chapters first): " + ", ".join(
                f"{c.title[:40]}={c.count} ch/latest {c.latest or '?'}" for c in cands[:8]))
        except Exception as e:
            dbg.log(f"copy details read failed: {type(e).__name__}")
    dbg.say(f"search page loaded: {len(cands)} matching title(s)")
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
            for i in n:                    # some APIs call it chapter_id / chapterId
                if isinstance(i, dict) and i.get("id") is None:
                    i["id"] = next((i[k] for k in ("chapter_id", "chapterId", "chapter_slug", "slug")
                                    if i.get(k) is not None), None)
                if isinstance(i, dict) and i.get("number") is None:
                    for k in ("chapter_num", "chapterNumber", "chapter_number", "num"):
                        if i.get(k) is not None:
                            i["number"] = i[k]
                            break
                if isinstance(i, dict) and not i.get("title"):
                    i["title"] = i.get("chapter_name") or i.get("name") or ""
            items = [i for i in n if isinstance(i, dict) and i.get("id") is not None
                     and (i.get("number") is not None or i.get("title"))]
            if len(items) > len(best):
                best = items
            stack.extend(i for i in n if isinstance(i, (dict, list)))
    return best


def _api_pages(page, base: str, mid: str, api: dict, token: str, dbg: Dbg) -> list[dict]:
    """Fetch every page of a paged chapters endpoint; [] if the first page already fails."""
    paged = "{page}" in api["url"]
    limits = [api.get("limit", 20)] + ([20] if api.get("limit", 20) != 20 else [])
    for limit in limits:
        items: list[dict] = []
        seen: set = set()
        for n in range(1, 301 if paged else 2):
            call = base + (api["url"].replace("{id}", mid).replace("{page}", str(n))
                           .replace("{limit}", str(limit))) + token
            resp = ev(page, JS_FETCH, call)
            dbg.log(f"chapters api: {call} -> HTTP {resp['status']}, {len(resp['text'])} bytes",
                    f"  starts: {resp['text'][:300]!r}")
            try:
                got = _chapter_dicts(json.loads(resp["text"])) if resp["status"] == 200 else []
            except Exception:
                got = []
            if not got:                    # empty page 1 = refused; empty later page = the end
                break
            new = [i for i in got if i["id"] not in seen]
            seen.update(i["id"] for i in new)
            items += new
            if not new or len(got) < limit or not paged:
                break
            page.wait_for_timeout(api.get("page_delay", 0))
        if items:
            return items
    return []


def chapters_from_api(page, url: str, cfg: dict, dbg: Dbg, captured: list[str] | None = None) -> list[Chapter]:
    """Full chapter list from the site's JSON endpoint (cfg["chapters_api"]); [] on failure.
    `captured` = URLs of the site's own chapter-API calls, used to copy a per-request token."""
    api = cfg["chapters_api"]
    p = urlparse(url)
    last = p.path.rstrip("/").rsplit("/", 1)[-1]
    if api.get("id_regex"):
        m = re.search(api["id_regex"], p.path)
        mid = m.group(1) if m else last
    else:
        mid = last
    base = f"{p.scheme}://{p.netloc}"
    try:
        items = _api_pages(page, base, mid, api, "", dbg)
        tp = api.get("token_param")
        if not items and tp and captured:      # refused without the token: reuse the site's own
            m = re.search(rf"[?&]{re.escape(tp)}=([^&]+)", captured[-1])
            if m:
                dbg.log(f"retrying with the site's own {tp}= token")
                items = _api_pages(page, base, mid, api, f"&{tp}={m.group(1)}", dbg)
        if not items and tp and not captured:
            dbg.log(f"no {tp}= token seen in the page's own requests")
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
        curl = base + (api["chapter_url"].replace("{id}", mid).replace("{slug}", last)
                       .replace("{cid}", str(it["id"])).replace("{num}", n.replace(".", "-")))
        out.setdefault(n, Chapter(n, val, curl, str(it.get("title", ""))))
    dbg.log(f"chapters api: {len(items)} entries -> {len(out)} distinct chapter numbers")
    return sorted(out.values(), key=lambda c: c.value)


def challenge_up(page, cfg: dict) -> bool:
    sel = cfg.get("challenge_selector")
    try:
        return bool(sel) and page.locator(sel).count() > 0
    except Exception:
        return False


def _turnstile_box(page, dbg: Dbg):
    """Bounding box of the Cloudflare checkbox iframe. It is nested inside the site's own
    same-origin frame (/@waf/challenge), so look through page.frames, not the popup's iframes."""
    urls = []
    for fr in page.frames:
        urls.append(fr.url)
        if "challenges.cloudflare.com" in fr.url:
            try:
                box = fr.frame_element().bounding_box()
                if box and box["width"] > 50:
                    return box
            except Exception:
                pass
    dbg.log("no Cloudflare checkbox frame found; frames: " + ", ".join(u[:60] for u in urls))
    return None


def _verify_failed(page) -> bool:
    for fr in page.frames:
        if "challenges.cloudflare.com" in fr.url:
            try:
                if fr.get_by_text("Verification failed").count() > 0:
                    return True
            except Exception:
                pass
    return False


def try_click_turnstile(page, cfg: dict, dbg: Dbg, secs: int = 20) -> bool:
    """Click the Cloudflare checkbox inside the popup (by coordinates). True if the popup went away."""
    t0 = time.time()
    clicked = 0
    while challenge_up(page, cfg) and time.time() - t0 < secs:
        if clicked >= 1 and _verify_failed(page):
            dbg.log("Cloudflare says 'Verification failed': this browser is being flagged as automated")
            break
        try:
            box = _turnstile_box(page, dbg) if clicked < 3 else None
            if box and (clicked == 0 or time.time() - t0 > 7 * clicked):
                x, y = box["x"] + 30, box["y"] + box["height"] / 2
                page.mouse.move(x - 60, y + 20, steps=8)
                page.mouse.move(x, y, steps=12)
                page.wait_for_timeout(300)
                page.mouse.click(x, y)
                clicked += 1
                dbg.log(f"clicked the verify checkbox at ({x:.0f},{y:.0f}) (try {clicked})")
        except Exception as e:
            if "closed" in str(e).lower():
                raise
            dbg.log(f"checkbox click failed: {type(e).__name__}: {str(e).splitlines()[0][:100]}")
        page.wait_for_timeout(1000)
    gone = not challenge_up(page, cfg)
    dbg.log("auto-click: popup " + ("gone" if gone else "still up"))
    return gone


def solve_challenge(page, cfg: dict, headed: bool, dbg: Dbg) -> bool:
    """A 'verify you're human' popup is up. Try clicking its checkbox; if that fails and the run
    is headed, wait for the person to solve it. True if gone."""
    dbg.say("clicking the verify box ...")
    if try_click_turnstile(page, cfg, dbg, 20 if not headed else 12):
        page.wait_for_timeout(2000)
        return True
    if not headed:
        dbg.say("verify box did not clear. Cloudflare flags headless browsers: install Xvfb "
                "(Arch: sudo pacman -S xorg-server-xvfb) or add --headed")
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
    if dbg.deadline:
        dbg.deadline += time.time() - t0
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
            cur = hrefs()
            if cur and cur != key:      # not the empty loading skeleton some sites show between pages
                return True
        return False

    def click_number(target: int) -> bool:
        """No 'next' button (comix.to drops it near the end): click the numbered button instead."""
        sel = cfg.get("num_selector")
        if not sel:
            return False
        try:
            return bool(page.evaluate("""([sel, t]) => {
                const b = [...document.querySelectorAll(sel)].find(e => e.textContent.trim() === String(t));
                if (!b || b.disabled) return false;
                b.scrollIntoView({block: 'center'}); b.click(); return true; }""", [sel, target]))
        except Exception:
            return False

    def click_next(cur: int = 0) -> bool | None:
        """True = clicked, False = no usable button (last page), None = click failed."""
        try:
            nxt = page.locator(cfg["next_selector"]).first
            if nxt.count() == 0:
                return click_number(cur + 1) if cur else False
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

    def stable_links() -> list[dict]:
        """The page's links once three reads 250 ms apart agree: a pager that swaps its rows in
        pieces would otherwise be read half-rendered (rows missing, rows of the old page mixed in)."""
        prev, cur, agree = None, [], 0
        for _ in range(14):
            cur = ev(page, JS_CHAPTER_LINKS, sel)
            k = tuple(l["href"] for l in cur)
            agree = agree + 1 if k == prev else 0
            if agree >= 2:             # three identical reads in a row (~0.5 s)
                break
            prev = k
            page.wait_for_timeout(250)
        return cur

    def row_num(r: dict):
        n, _ = chapter_number(r["href"], r["text"], cfg)
        if n is None and r.get("title"):
            n, _ = chapter_number(r["href"], r["title"], cfg)
        return n

    def have_rows() -> int:
        # total_distinct: the page's total counts chapters, but links can repeat or be extras
        # (buttons, other sections), so count distinct chapter numbers instead of links
        return len({row_num(r) for r in raw} - {None}) if cfg.get("total_distinct") else len(raw)

    for n in range(1, max_pages + 1):
        links = stable_links() if cfg.get("total_distinct") else ev(page, JS_CHAPTER_LINKS, sel)
        key = tuple(l["href"] for l in links)
        new = [l for l in links if l["href"] not in seen]
        seen.update(l["href"] for l in new)
        raw += new
        dbg.log(f"list page {n}: {len(links)} links, {len(new)} new")
        if n == 1 or n % 3 == 0:
            dbg.say(f"chapter list page {n}: {have_rows()}" + (f" of {total}" if total else "") + " rows so far")
        if not new:
            break
        if dbg.expired():
            stopped = f"site time limit reached after list page {n} (raise --site-timeout)"
            dbg.log(stopped)
            break
        if cfg.get("page_delay"):
            page.wait_for_timeout(cfg["page_delay"])
        if total and have_rows() >= total:
            break
        clicked = click_next(n)
        if clicked is not True:
            dbg.log(f"list page {n}: no usable next button "
                    f"({'missing/disabled' if clicked is False else 'click failed'}); stopping")
            break
        if wait_change(key, 6):
            continue
        # the next page never came: a security popup, or just slow
        if challenge_up(page, cfg):
            if solve_challenge(page, cfg, headed, dbg):
                if wait_change(key, 8) or (click_next(n) is True and wait_change(key, 8)):
                    continue
                stopped = f"list stopped after page {n} even after the security check"
            else:
                stopped = (f"a security check popped up after list page {n} and the run is headless; "
                           f"re-run with --headed (solve it, add --profile cf_profile to keep the session)")
        else:
            stopped = f"list page {n + 1} did not load after clicking next"
        dbg.log(stopped)
        break
    if total and have_rows() < total:
        dbg.warning = (f"read {have_rows()} of {total} list rows"
                       + (f": {stopped}" if stopped else ""))
    elif stopped:
        dbg.warning = stopped
    return raw


JS_VLIST_INFO = r"""
(sel) => {
  const c = document.querySelector(sel);
  if (!c) return null;
  const r = c.getBoundingClientRect();
  const item = c.querySelector('[aria-setsize]');
  return {top: r.top + window.scrollY, height: Math.max(r.height, c.scrollHeight || 0),
          total: item ? parseInt(item.getAttribute('aria-setsize'), 10) || 0 : 0,
          vh: window.innerHeight};
}
"""


def collect_virtual(page, cfg: dict, dbg: Dbg) -> list[dict]:
    """Chapter links from a windowed list: scroll through it in steps, merging what renders."""
    sel, csel = cfg["virtual_list"], cfg.get("chapter_selector")
    info = ev(page, JS_VLIST_INFO, sel)
    if not info:
        dbg.log(f"virtual list {sel!r} not found; reading the links that are on the page")
        return ev(page, JS_CHAPTER_LINKS, csel)
    seen: dict[str, dict] = {}
    step = max(300, int(info["vh"] * 0.5))        # rows render a few screens either side, so this is safe
    y, steps = max(0, info["top"] - info["vh"] * 0.2), 0
    while steps < 400:
        page.evaluate("y => window.scrollTo(0, y)", y)
        page.wait_for_timeout(cfg.get("scroll_delay", 250))
        for r in ev(page, JS_CHAPTER_LINKS, csel):
            seen.setdefault(r["href"], r)
        info = ev(page, JS_VLIST_INFO, sel) or info          # height can settle as rows are measured
        steps += 1
        if y >= info["top"] + info["height"]:
            break
        y += step
    dbg.log(f"virtual list: {steps} scroll steps, {len(seen)} rows read"
            + (f" (list says {info['total']} items)" if info["total"] else ""))
    if info["total"] and len(seen) < info["total"]:
        dbg.warning = f"chapter list has {info['total']} items but only {len(seen)} were read"
    return list(seen.values())


def get_chapters(page, url: str, cfg: dict, args, dbg: Dbg) -> list[Chapter]:
    cu = cfg.get("chapters_url")
    target = re.sub(cu[0], cu[1], url) if cu else url
    dbg.log("", f"== series page: {target}")
    dbg.say("opening the series page")
    captured: list[str] = []
    api_hint = (cfg.get("chapters_api") or {}).get("token_param")
    handler = (lambda r: captured.append(r.url) if "/chapters" in r.url and f"{api_hint}=" in r.url else None)
    if api_hint:
        page.on("request", handler)
    try:
        load(page, target, args.headed, cfg.get("series_wait"))
    except Exception:
        if api_hint:
            page.remove_listener("request", handler)
        raise
    if cfg.get("challenge_selector"):          # comix: the chapter API answers 403 until this is solved
        for _ in range(24):                    # the popup can appear a moment after load
            if challenge_up(page, cfg):
                break
            page.wait_for_timeout(250)
        if challenge_up(page, cfg):
            dbg.say("security check popup is up; trying to pass it")
            if not solve_challenge(page, cfg, args.headed, dbg):
                dbg.warning = ("a security check is blocking the chapter list; re-run with --headed "
                               "--chrome --profile cf_profile (tick the box once; later runs reuse it)")
            dbg.snap(page, "after_challenge")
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
        chapters = chapters_from_api(page, page.url, cfg, dbg, captured)
        if chapters:
            dbg.snap(page, "series")
            return chapters
        dbg.say("chapter API refused us; reading the on-page chapter list instead")
    ps = cfg.get("page_size")
    if ps:                                   # fewer pages to click through (mangaball: 5 -> 20 per page)
        try:
            page.select_option(ps["selector"], ps["value"], timeout=3000)
            page.wait_for_timeout(800)
            dbg.log(f"page size set to {ps['value']}")
        except Exception as e:
            dbg.log(f"page size select failed: {type(e).__name__}")
    if cfg.get("chapter_rows"):
        cr = cfg["chapter_rows"]
        raw = ev(page, JS_CHAPTER_ROWS, cr)
        hf = cr.get("href_from")
        if hf:
            for r in raw:
                r["href"] = r["href"].replace(hf[0], hf[1], 1)
    elif cfg.get("next_selector"):
        raw = collect_pages(page, cfg, dbg, args.headed)
    elif cfg.get("virtual_list"):
        raw = collect_virtual(page, cfg, dbg)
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
    dbg = Dbg(args.debug, site_tag("https://" + domain), getattr(args, "site_timeout", 0))
    t0 = time.time()
    try:
        if cfg.get("handler") == "mangadex":
            res.series, res.search_url = search_mangadex(query, args, dbg)
        else:
            res.series, res.search_url = search_browser(ctx, domain, cfg, query, args, dbg)
    except Exception as e:
        first = (str(e).splitlines() or [""])[0]
        res.error = f"{type(e).__name__}: {first}"[:220]
        if "TargetClosed" in type(e).__name__:
            res.error = "the browser window was closed (or crashed) during the run; leave it open until the run ends"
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
                if s.latest:
                    print(f"{'':>13}the site's own listing shows latest chapter {s.latest} (so roughly 1-{s.latest})")
            if s.note:
                print(f"{'':>13}! {s.note}")
            for o in r.series[1:]:
                extra = f"  [{o.count} ch, latest {o.latest or '?'}]" if o.count else ""
                print(f"{'':>13}also matched: {o.title} ({o.score:.2f}){extra} {o.url}")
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
                "chapter_count": len(s.chapters), "note": s.note, "latest_listed": s.latest,
                "chapters": [{"number": c.num, "url": c.url} for c in s.chapters],
            } for s in r.series],
        })
    return out


# ---- driver -----------------------------------------------------------------
def select_sites(names: str | None, include_mirrors: bool) -> list[str]:
    known = [row["domain"] for row in supported_sites()]
    if names:
        wanted = [n.strip().lower() for n in names.split(",") if n.strip()]
        # substring match (--sites fanfox), but mirror sites only when named in full or with --include-mirrors
        chosen = [d for d in known if any(w in d for w in wanted)
                  and (include_mirrors or not site_cfg(d).get("mirror_of") or d in wanted)]
        # allow sites that aren't in manga_dl yet but are in SEARCH or given as full domains
        chosen += [w for w in wanted if "." in w and w not in chosen and not any(w in d for d in known)]
        return chosen
    return [d for d in known
            if not site_cfg(d).get("disabled")
            and (include_mirrors or not site_cfg(d).get("mirror_of"))]


def _find_browser(path: str | None) -> str | None:
    import shutil
    for c in ([path] if path else []) + ["chromium", "google-chrome-stable", "google-chrome",
                                        "chrome", "brave", "brave-browser", "chromium-browser"]:
        if c and (shutil.which(c) or Path(c).is_file()):
            return shutil.which(c) or c
    return None


def launch_for_cdp(args):
    """Start the system Chromium/Chrome ourselves (own profile dir, remote-debugging port) and
    return (process, cdp_url). Same thing as starting it by hand, but headless and automatic."""
    import socket
    import subprocess
    import urllib.request
    exe = _find_browser(getattr(args, "browser_path", None) or os.environ.get("MANGA_BROWSER"))
    if not exe:
        raise SystemExit("--launch: no chromium/chrome/brave found on PATH; give --browser-path /path/to/it")
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    prof = Path(args.profile or "~/cf_chrome").expanduser().resolve()
    import shutil
    cmd = [exe, f"--remote-debugging-port={port}", f"--user-data-dir={prof}",
           "--no-first-run", "--no-default-browser-check", "--disable-background-networking"]
    cmd += os.environ.get("MANGA_BROWSER_ARGS", "").split()      # e.g. --no-sandbox inside a container
    env, extra = None, []
    if not args.headed:
        # Cloudflare fingerprints headless Chromium and fails the check. A normal (headed) browser
        # on a virtual display (Xvfb) passes, and nothing shows on your screen.
        xvfb = shutil.which("Xvfb")
        if xvfb:
            xp = subprocess.Popen([xvfb, "-displayfd", "1", "-screen", "0", "1280x2000x24", "-nolisten", "tcp"],
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            num = (xp.stdout.readline() or "").strip()
            if num.isdigit():
                extra.append(xp)
                env = {k: v for k, v in os.environ.items() if k != "WAYLAND_DISPLAY"}
                env["DISPLAY"] = f":{num}"
                cmd += ["--ozone-platform=x11", "--window-size=1280,2000", "--window-position=0,0"]
            else:
                xp.terminate()
        if env is None:
            note("(no Xvfb found: using headless, which Cloudflare often rejects. "
                 "Arch: sudo pacman -S xorg-server-xvfb)")
            cmd += ["--headless=new", "--window-size=1280,2000",
                    "--user-agent=" + UA.replace("HeadlessChrome", "Chrome")]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    extra.append(proc)

    class _Group:
        def terminate(self):
            for q in reversed(extra):
                try:
                    q.terminate()
                except Exception:
                    pass

        def quit(self, browser=None, secs: float = 10):
            """Ask the browser to close itself (Browser.close) so it writes its cookies to the
            profile; a plain SIGTERM right after the run can lose the Cloudflare cookie that
            was just earned, which is what made the check come back on the next run."""
            try:
                if browser is not None:
                    browser.new_browser_cdp_session().send("Browser.close")
            except Exception:
                pass
            try:
                proc.wait(timeout=secs)
            except Exception:
                pass
            self.terminate()
    url = f"http://127.0.0.1:{port}"
    for _ in range(80):
        try:
            urllib.request.urlopen(url + "/json/version", timeout=1).read()
            return _Group(), url
        except Exception:
            if proc.poll() is not None:
                _Group().terminate()
                raise SystemExit(f"--launch: {exe} exited at once (is another instance using {prof}?)")
            time.sleep(0.25)
    _Group().terminate()
    raise SystemExit("--launch: browser did not open its debugging port")


from contextlib import contextmanager


@contextmanager
def site_context(pw, ctx, domain: str, args):
    """The browser context to use for one site. Sites flagged "launch" in SEARCH get their own
    system Chromium (started + stopped here) unless --cdp / --launch / --no-launch say otherwise."""
    cfg = site_cfg(domain)
    if (not cfg.get("launch") or getattr(args, "cdp", None) or getattr(args, "launch", False)
            or getattr(args, "no_launch", False)):
        yield ctx
        return
    sub = argparse.Namespace(**vars(args))
    sub.profile = getattr(args, "profile", None) or cfg.get("profile", "~/cf_chrome")
    try:
        proc, url = launch_for_cdp(sub)
        note(f"(browser profile: {Path(sub.profile).expanduser()})")
    except SystemExit as e:
        note(f"(auto-launch skipped: {e}; using the default browser)")
        yield ctx
        return
    br = None
    try:
        br = pw.chromium.connect_over_cdp(url)
        yield br.contexts[0] if br.contexts else br.new_context()
    finally:
        proc.quit(br)              # graceful: lets Chrome save the profile's cookies first
        try:
            if br:
                br.close()
        except Exception:
            pass


def open_browser(pw, args):
    # Headed: use the window's real size. manga_dl's 3000px-tall viewport is for scrolling
    # readers; in a visible window it pushes centred popups (security checks) far below the
    # screen where they can't be seen or clicked.
    cdp = getattr(args, "cdp", None)
    if cdp:                                   # attach to a Chrome you started yourself
        browser = pw.chromium.connect_over_cdp(cdp)
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        return browser, ctx
    chrome = getattr(args, "chrome", False)   # installed Google Chrome, no fake UA / automation flag
    kw = {"channel": "chrome", "ignore_default_args": ["--enable-automation"]} if chrome else {}
    ua = {} if chrome else {"user_agent": UA}
    view = {"no_viewport": True} if args.headed else {"viewport": VIEWPORT}
    if args.profile:
        ctx = pw.chromium.launch_persistent_context(
            str(args.profile), headless=not args.headed, args=BROWSER_ARGS, **ua, **kw, **view)
        browser = None
    else:
        browser = pw.chromium.launch(headless=not args.headed, args=BROWSER_ARGS, **kw)
        ctx = browser.new_context(**ua, **view)
    if not chrome:
        ctx.add_init_script(HIDE_WEBDRIVER)
    return browser, ctx


def _needs_own_chrome(domain: str, args) -> bool:
    """True when site_context() will start the shared system Chromium (profile ~/cf_chrome) for this site.
    Only one such browser can use that profile at a time."""
    return bool(site_cfg(domain).get("launch")) and not (
        getattr(args, "cdp", None) or getattr(args, "launch", False) or getattr(args, "no_launch", False))


def search_all(query: str, sites: list[str] | None = None, *, headed: bool = False,
               debug: bool = False, profile: str | None = None, min_score: float = MIN_SCORE,
               max_results: int = MAX_RESULTS, series_per_site: int = SERIES_PER_SITE,
               include_mirrors: bool = False, links: bool = False,
               stop_after: int = STOP_AFTER, chrome: bool = False,
               cdp: str | None = None, launch: bool = False,
               browser_path: str | None = None, no_launch: bool = False,
               site_timeout: float = 240, workers: int = WORKERS) -> list[SiteResult]:
    """Search every (or the given) supported site; returns one SiteResult per site searched.
    `workers` sites are searched at the same time (each worker has its own browser; sites that need the
    shared Cloudflare Chrome profile take turns). Stops early once `stop_after` sites have a match
    (0 = search them all), so the list can be shorter than the number of sites; with workers > 1 the
    sites already running when the limit is hit still finish."""
    global _STATUS_ON
    args = argparse.Namespace(headed=headed, debug=debug, profile=profile, min_score=min_score,
                              max_results=max_results, series_per_site=series_per_site, links=links,
                              chrome=chrome, cdp=cdp, launch=launch, browser_path=browser_path,
                              no_launch=no_launch, site_timeout=site_timeout)
    known = [row["domain"] for row in supported_sites()]
    if sites and all(s in known for s in sites):      # already exact domains (as main() passes):
        domains = list(sites)                         # don't substring-match m.fanfox.net back in
    else:
        domains = select_sites(",".join(sites) if sites else None, include_mirrors)

    workers = max(1, int(workers or 1))
    if workers > 1 and (args.cdp or args.launch or args.profile):
        # one shared browser / one profile dir cannot be driven from two threads at once
        print("      (--cdp / --launch / --profile use a single browser: searching one site at a time)",
              file=sys.stderr)
        workers = 1
    workers = min(workers, max(1, len(domains)))
    if workers == 1:
        return _search_serial(query, domains, args, stop_after)

    _STATUS_ON = sys.stderr.isatty()
    lock = threading.Lock()                 # guards pending / results / counters
    chrome_lock = threading.Lock()          # held while a site runs in the shared ~/cf_chrome browser
    pending = list(range(len(domains)))     # indexes into domains, in search order
    results: dict[int, SiteResult] = {}
    state = {"started": 0, "done": 0, "stopped": False}

    def take():
        """Next site this worker may start: (index, holds_chrome_lock), None = nothing left,
        'wait' = only a Chrome-profile site is left and another worker is using it."""
        with lock:
            if state["stopped"] or not pending:
                return None
            for k, i in enumerate(pending):
                if _needs_own_chrome(domains[i], args):
                    if not chrome_lock.acquire(blocking=False):
                        continue
                    pending.pop(k)
                    state["started"] += 1
                    return i, True
                pending.pop(k)
                state["started"] += 1
                return i, False
            return "wait"

    def worker():
        pw_cm = sync_playwright()
        pw = pw_cm.start()
        browser = ctx = None
        try:
            while True:
                job = take()
                if job is None:
                    return
                if job == "wait":
                    time.sleep(0.5)
                    continue
                i, held = job
                d = domains[i]
                _TL.buf, _TL.domain = [], d
                with _OUT_LOCK:
                    _ACTIVE[d] = "starting"
                    _status_clear()
                    _status_draw()
                try:
                    if not held and ctx is None:            # default browser, opened the first time it is needed
                        browser, ctx = open_browser(pw, args)
                    with site_context(pw, ctx, d, args) as sctx:
                        r = run_site(sctx, d, query, args)
                except BaseException as e:                  # browser would not start, etc.: report it, go on
                    if isinstance(e, KeyboardInterrupt):
                        raise
                    r = SiteResult(d, site_cfg(d).get("status", "guess"),
                                   error=f"{type(e).__name__}: {(str(e).splitlines() or [''])[0]}"[:220])
                finally:
                    if held:
                        chrome_lock.release()
                tail = r.error or (f"{len(r.series)} match(es)"
                                   + (f", {len(r.series[0].chapters)} chapters" if r.series and r.series[0].fetched else ""))
                lines, _TL.buf = _TL.buf, None
                with _OUT_LOCK:
                    _ACTIVE.pop(d, None)
                with lock:
                    state["done"] += 1              # numbered by finishing order, not by search order
                    _emit("\n".join([f"[{state['done']}/{len(domains)}] {d} ..."] + lines
                                     + [f"      {tail}  ({r.seconds:.0f}s)"]))
                    results[i] = r
                    found = sum(1 for x in results.values() if x.series and not x.error)
                    if stop_after and found >= stop_after and pending and not state["stopped"]:
                        state["stopped"] = True
                        _emit(f"      {found} sites have it - stopping ({len(pending)} not searched; "
                              f"--stop-after 0 searches all)")
        finally:
            try:
                if browser or ctx:
                    (browser or ctx).close()
            except Exception:
                pass
            try:
                pw_cm.stop()
            except Exception:
                pass

    threads = [threading.Thread(target=worker, name=f"search-{n + 1}", daemon=True) for n in range(workers)]
    try:
        for t in threads:
            t.start()
            time.sleep(0.4)                 # stagger the browser start-ups a little
        while any(t.is_alive() for t in threads):
            for t in threads:
                t.join(0.2)
    finally:
        with _OUT_LOCK:
            _status_clear()
            _STATUS_ON = False
            _ACTIVE.clear()
    return [results[i] for i in sorted(results)]


def _search_serial(query: str, domains: list[str], args, stop_after: int) -> list[SiteResult]:
    """One site at a time (the original behaviour)."""
    results = []
    proc = None
    if getattr(args, "launch", False) and not getattr(args, "cdp", None):
        proc, args.cdp = launch_for_cdp(args)
    with sync_playwright() as pw:
        explicit = bool(args.cdp or args.launch or args.no_launch)
        need_default = explicit or any(not site_cfg(d).get("launch") for d in domains)
        browser, ctx = open_browser(pw, args) if need_default else (None, None)
        try:
            for i, d in enumerate(domains, 1):
                print(f"[{i}/{len(domains)}] {d} ...", file=sys.stderr, flush=True)
                with site_context(pw, ctx, d, args) as sctx:
                    r = run_site(sctx, d, query, args)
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
            if proc:
                proc.quit(browser)
            try:
                if browser or ctx:
                    (browser or ctx).close()
            except Exception:
                pass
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
    ap.add_argument("--chrome", action="store_true",
                    help="use installed Google Chrome (real UA, no automation flag); Cloudflare's "
                         "checkbox is far likelier to pass than in Playwright's Chromium")
    ap.add_argument("--cdp", metavar="URL",
                    help="attach to a Chrome you started yourself, e.g. http://127.0.0.1:9222")
    ap.add_argument("--launch", action="store_true",
                    help="start the system Chromium/Chrome/Brave yourself-style (headless unless --headed) "
                         "and attach to it; profile dir = --profile (default cf_chrome)")
    ap.add_argument("--no-launch", action="store_true",
                    help="don't auto-launch the system Chromium for sites that want it (comix.to)")
    ap.add_argument("--site-timeout", type=float, default=240, metavar="SECS",
                    help="max seconds per site for the chapter list, 0 = no limit (default 240)")
    ap.add_argument("--workers", type=int, default=WORKERS, metavar="N",
                    help=f"search N sites at the same time (default {WORKERS}); each worker runs its own "
                         "browser. Sites that need the shared Cloudflare Chrome profile take turns. "
                         "Ignored (1) with --cdp / --launch / --profile")
    ap.add_argument("--browser-path", metavar="EXE", help="browser binary for --launch")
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
            sc = site_score(d)
            print(f"{(f'{sc:.2f}' if sc else '-'):>6} {cfg.get('status', 'guess'):<8} {kind:<11} {d}")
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
                         profile=args.profile, chrome=args.chrome, cdp=args.cdp, launch=args.launch,
                         browser_path=args.browser_path, no_launch=args.no_launch,
                         site_timeout=args.site_timeout, min_score=args.min_score,
                         max_results=args.max_results, series_per_site=args.series_per_site,
                         include_mirrors=True, links=args.links, stop_after=args.stop_after,
                         workers=args.workers)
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
