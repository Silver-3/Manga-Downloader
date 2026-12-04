#!/usr/bin/env python3
r"""
manga_dl.py - download manga chapters as .cbz files named "Chapter 000.0.cbz" (volumes: "Volume 00.0.cbz")

QUICK START
    pip install playwright
    playwright install chromium
    python manga_dl.py "<chapter url>"

USAGE
    python manga_dl.py URL [URL ...] [-o DIR] [--debug]
    python manga_dl.py --list urls.txt [-o DIR] [--debug]    # one URL per line, '#' = comment
    python manga_dl.py --sites                               # show supported sites + status
    python manga_dl.py --write-sites [FILE]                  # write supported_sites.json
    python test_sites.py                                     # benchmark the sites -> site_scores.json
                                                             # (--sites / the site list are ordered by score)

OPTIONS
    -o, --out DIR      where the .cbz files go (default: current directory)
    --series-info F    series info JSON from manga_metadata.py --json: every .cbz gets a ComicInfo.xml
                       (series, chapter number, summary, genres). No reading direction is written
    --clone-from CBZ   copy the ComicInfo.xml of an existing chapter into each new .cbz, changing only
                       <Number> and the "source: <site>" line (instead of --series-info)
    --number N         chapter number for that ComicInfo.xml (default: read from the file name)
    -l, --list FILE    read URLs from a text file as well as the command line
    --debug            print progress and write debug/debug_<domain>.txt / .png / .html
                       (send the .txt when a site misbehaves; it is small and has
                       everything needed to write a site config)
    --headed           show the browser window (Cloudflare checks are clicked automatically either way)

CLOUDFLARE
    Sites flagged "system_chrome" run in your real Chrome/Chromium, taken from the profile pool in
    cf_pool.py (profiles/profile1 ... profile5 next to this script). Parallel downloads (mangacli.sh,
    test_sites.py) each get a free profile; when all are busy a download opens a new tab in an
    already-open one, or waits. The check itself is passed by wait_for_cloudflare() clicking the
    Turnstile box automatically; nothing has to be solved by hand or kept between runs.
    (The old --profile DIR flag is still accepted but does nothing.)

OUTPUT
    "Chapter 000.0.cbz": chapter number zero-padded to CHAPTER_DIGITS, decimal part only when there
    is one (1 -> Chapter 001, 131 -> Chapter 131, 12.5 -> Chapter 012.5). Volumes are
    "Volume 00.0.cbz", padded to VOLUME_DIGITS (3 -> Volume 03, 2.5 -> Volume 02.5). A page with
    neither (a oneshot) keeps its title as the file name. The series name is not in the file name:
    use a separate -o folder per series (mangacli.sh does). Pages inside are 001.ext, 002.ext, ...
    in reading order. The tool exits non-zero if any URL failed and lists them at the end.

SUPPORTED SITES
    Run --sites for the live list. The same data is written to supported_sites.json by
    --write-sites, so other scripts can read it without importing this module:
        {"sites": [{"domain", "mode": "api|browser|paged", "example", "notes",
                    "status": {"download": "...", "search": "..."}}]}
    "download" is this script's status for the site (set in SITE_INFO below); "search" is
    manga_search.py's status for it (set in SEARCH there), so each is tuned separately.
    Status: working (confirmed), configured (built from a debug file, not re-run yet),
    guess (layout never seen; generic logic), blocked (a Cloudflare check the auto-click can't pass).
    Unlisted sites go through the generic logic and often work.

USING IT FROM OTHER SCRIPTS
    from manga_dl import download_chapter, is_supported, supported_sites, site_status
    cbz = download_chapter(url, out_dir="library", debug=False)   # -> Path
    is_supported(url)       # True if the domain has a config
    site_status(url)        # download status: "working" / "configured" / "guess" / "blocked" / "generic"
    site_status(url, "search")   # the same for manga_search.py
    supported_sites()       # list of dicts, same shape as supported_sites.json
    The module also exposes SITES (the per-site configs) and normalize_title /
    pad_chapter if you want the same naming elsewhere.

HOW IT WORKS
    mangadex.org           official API, no browser.
    one page per URL       (mangahere, fanfox) visits page 1..N and reads the main image.
    everything else        headless Chromium with a tall (3000px) viewport; scrolls or
                           flips the reader, collecting every page image as it loads
                           (in-page fetch, canvas draw for blob: images, referer download
                           for cross-origin hosts). Pages are sorted by page number, else
                           by position on the page.

ADDING A SITE
    1. python manga_dl.py URL --debug      (writes debug/debug_<domain>.txt)
    2. In the .txt, find the page images' class/id/attribute and add to SITES:
           "example.com": {"selector": "img.page", "title_strip": [r"\s*\|\s*Example$"]}
       Keys: selector, title_strip, title_js, title_pattern, url_chapter, query, group,
       expected_js, eager, dismiss, paged, handler (see the comment above SITES).
    3. Add an entry in SITE_INFO (status + example URL) so it shows up in --sites.

KNOWN LIMITS
    Locked/paid chapters that the
    site itself won't show you can't be downloaded. Sites change; if one breaks, re-run
    with --debug.
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import statistics
import struct
import sys
import time
import traceback
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from playwright.sync_api import sync_playwright

import cf_pool                       # shared pool of system-Chrome profiles (profiles/ folder)

from site_scores import site_score   # speed scores written by test_sites.py (0 = not tested)

DEBUG_DIR = Path("debug")      # --debug files (txt/png/html) go here; created when needed

# ---- tunables ---------------------------------------------------------------
MIN_SIDE = 300          # ignore images smaller than this (logos, icons, ads); 0 if site has a selector
# A tall viewport is the headless equivalent of "zooming out": far more of the
# page is in view (and lazy-loads) per scroll step.
VIEWPORT = {"width": 1280, "height": 3000}
SCROLL_FRACTION = 0.9   # fraction of the viewport to scroll per tick
SCROLL_PAUSE = 0.1      # seconds to let things settle after each tick
SETTLE_PASSES = 4       # stop after this many bottom-of-page checks with nothing new
MAX_SECONDS = 300       # hard cap on the scroll phase
CHAPTER_DIGITS = 3      # zero-pad chapter number to this many digits (1 -> 001)
VOLUME_DIGITS = 2       # zero-pad volume number to this many digits (3 -> 03)
CF_WAIT = 45            # seconds to keep auto-clicking a Cloudflare check before giving up
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
BROWSER_ARGS = ["--disable-blink-features=AutomationControlled"]
HIDE_WEBDRIVER = "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"

# ---- per-site hooks (add new sites here) ------------------------------------
#   title_strip   : regexes removed from the title before normalising it
#   title_js      : JS returning a better title than <title> (e.g. an og:title meta)
#   title_pattern : regex with named groups (name, num) when the title isn't "... Chapter N"
#   url_chapter   : regex (1 group) to read the chapter number from the URL when the
#                   title has none
#   query         : query params the site needs in the URL
#   selector      : CSS selector that matches ONLY the real page images
#   group         : CSS selector of the container holding 1-2 pages (spreads)
#   expected_js   : JS returning the chapter's total page count, if the page shows it
#   eager         : every page <img> is in the DOM from the start, so stop scrolling as
#                   soon as all of them are collected
#   num_parent    : CSS selector of an ancestor whose data-page/data-number is the page number
#                   (for canvas/img elements that carry no number themselves)
#   dismiss       : CSS selectors of popups/close buttons to click (tried every step)
#   paged         : one page per URL: {"count_js": JS -> page count,
#                   "page_url": (regex, template with {n}),
#                   "selector_tmpl": optional per-page selector with {n}}; visits every page
#   handler       : skip the browser entirely and use a dedicated downloader (API sites)
_MANGAHERE_PAGED = {
    "count_js": "() => window.imagecount || null",
    "page_url": (r"/\d+\.html$", "/{n}.html"),
}
_NATO = {   # manganato.gg / nelomanga.net / vegetamanga.com share one engine (GUESS)
    "title_strip": [r"\s*[-|–—]\s*(?:Manga\s*Nato|Manga\s*Nelo|Nelo\s*Manga|Vegeta\s*Manga).*$"],
    "selector": ".container-chapter-reader img",
    "eager": True,      # every page <img> is in the DOM at load: stop as soon as all are collected
    # Cloudflare keeps re-challenging Playwright's own Chromium (endless loop), so these sites run in
    # the system Chrome, taken from the profile pool (cf_pool.py) and passed by the auto-click.
    "system_chrome": True,
}
SITES = {
    "mangadex.org": {"handler": "mangadex"},
    "mangaplus.shueisha.co.jp": {
        # title looks like "[#001] <name> | MANGA Plus"
        "title_strip": [r"\s*[-|–—]\s*MANGA\s*Plus.*$"],
        "title_pattern": r"^\[#?(?P<num>\d+(?:\.\d+)?)\]\s*(?P<name>.+)$",
        "selector": "img.zao-image",        # pages are decrypted blob: images
        "group": ".zao-container",          # a spread = 2 pages in one container
        # NB: the footer total (e.g. 52) also counts the 3 ad/banner/last pages, so
        # it is not used as an expected count here.
    },
    "mangafire.to": {
        "title_strip": [r"\s*[-|–—]\s*MangaFire.*$"],
    },
    "mangadot.net": {
        "title_strip": [r"\s*[-|–—]\s*MangaDot.*$"],
        "query": {"source": "user"},   # chapter page won't load without this
    },
    "mangacherri.com": {
        # title looks like "Read <name> Chapter 1 free at MangaCherri"
        "title_strip": [r"\s+free at MangaCherri.*$"],
        "selector": "img[data-page]",   # only real pages, not ads/covers/logos
    },
    "mgeko.cc": {
        # title looks like "Manga: <name> Chapter - 1-eng-li"
        "title_strip": [r"^\s*Manga:\s*", r"\s*[-|–—]\s*Mgeko.*$"],
        # real pages have id="image-N"; the trailing "Mgeko credits" image doesn't
        "selector": 'img.mgr-page[id^="image-"]',
    },
    "asurascans.com": {
        # title looks like "<name> Chapter 1 - Read Online | Asura Scans"
        "title_strip": [r"\s*[-|–—]\s*Read Online.*$", r"\s*[-|–—]\s*Asura\s*Scans?.*$"],
        "selector": "img[data-page-index]",   # pages only; comment images/avatars excluded
    },
    "mangakatana.com": {
        "selector": "#imgs .wrap_img img",    # long strip; avatars/comment images excluded
    },
    "weebcentral.com": {
        # title looks like "Chapter 1 | <name> | Weeb Central"
        "title_strip": [r"\s*\|\s*Weeb Central\s*$"],
        "title_pattern": r"^Chapter (?P<num>\d+(?:\.\d+)?)\s+(?P<name>.+)$",
        "selector": "section#chapter-images img",
    },
    "atsu.moe": {
        "selector": "#reader-scroll-inner img",   # reader strip only, not comment images
    },
    "comix.to": {
        # title looks like "<name> · Ch.1"
        "selector": "img.rpage-page__img",
        # a "Verify you're human" pop-up (div.wafcap, Cloudflare Turnstile in an iframe) covers the reader
        # until it is clicked; _cf_blocked() sees it. System Chrome, like the other Cloudflare sites.
        "system_chrome": True,
        # the reader draws only the ~5 pages near the viewport (so the DOM count says "5" while the strip
        # has ~200), and the default step came out at the 200px minimum: use a big fixed step instead
        "scroll_px": 2500,
    },
    "toonkotsu.com": {
        # Configured from a debug file. Cloudflare: runs in the system Chrome (profile pool); the check is auto-clicked.
        # Paged reader (div.reader-paged): only ~3 pages exist in the DOM at a time, as blob: images
        # (alt="Page N"), so scrolling finds nothing; ArrowRight flips a page. The pill "1 / 13"
        # gives the real page count and position (NOT "Ch. 1.1 / 29", which is the chapter count).
        "title_strip": [r"\s*[-|–—·]\s*Read Manga Online.*$", r"\s*[-|–—·]\s*Toon\s*Kotsu.*$"],
        "selector": ".reader-page-box img",
        "dismiss": [".reader-intro button.ok"],      # "The reader's controls" tip
        "page_pos_js": "() => { const m = ((document.querySelector('.reader-pill strong') || {}).textContent"
                       " || '').match(/(\\d+)\\s*\\/\\s*(\\d+)/); return m ? [+m[1], +m[2]] : null; }",
        "expected_js": "() => { const m = ((document.querySelector('.reader-pill strong') || {}).textContent"
                       " || '').match(/\\/\\s*(\\d+)/); return m ? +m[1] : null; }",
        "next_key": "ArrowRight",        # data-direction="ltr" in the debug file; use ArrowLeft if rtl
        "system_chrome": True,
    },
    "zazamanga.com": {
        "selector": "img.wp-manga-chapter-img",   # includes the thin sliced pages
        "eager": True,
    },
    "mangaball.com": {
        # <title> truncates long names with "..."; og:title has the full one
        "title_js": "() => (document.querySelector('meta[property=\"og:title\"]') || {}).content",
        "title_strip": [r"\s*[-|]\s*Korean Manhwa.*$", r"\s*\|\s*MangaBall.*$"],
        "selector": 'div[class~="max-w-[800px]"] img',
    },
    "mangahere.cc": {
        # title looks like "<name> 1 - Read <name> Chapter 1 Online - Page 1"
        "title_pattern": r"^.*? - Read (?P<name>.+?) Chapter (?P<num>\d+(?:\.\d+)?)\b",
        "url_chapter": r"/c(\d+(?:\.\d+)?)/",
        "selector": "img.reader-main-img",
        "paged": _MANGAHERE_PAGED,
    },
    "fanfox.net": {   # desktop site: the whole chapter is one lazy-loaded strip on every N.html
        # title looks like "<n> 1 - Read <n> 1 Online - Page 1"
        "title_pattern": r"^.*? - Read (?P<name>.+?) (?P<num>\d+(?:\.\d+)?) Online\b",
        "url_chapter": r"/c(\d+(?:\.\d+)?)/",
        "selector": "img.reader-main-img",     # lazy: starts as a loading.jpg placeholder
        "expected_js": "() => window.imagecount || null",
    },
    "m.fanfox.net": {   # mobile site: title is just the series name; page list is a <select>
        "url_chapter": r"/c(\d+(?:\.\d+)?)/",
        "selector": "img#image",
        "paged": {
            "count_js": "() => document.querySelectorAll('select.mangaread-page option').length || null",
            "page_url": (r"/\d+\.html$", "/{n}.html"),
        },
    },
    # ---- new sites (GUESS: layouts not seen yet)
    "manganato.gg": _NATO,
    "nelomanga.net": _NATO,
    "vegetamanga.com": _NATO,    # nelomanga's chapter links point here
    "kagane.moe": {
        # Configured from a debug file. Cloudflare loops on Playwright's Chromium, so run in the system
        # Chrome (profile pool, cf_pool.py); the check is auto-clicked.
        # Scroll reader: one div[data-page=N] per page (77 for a 77-page chapter), virtualized (only pages near
        # the viewport are rendered). Each page has a hidden blob: <img alt="Page N"> plus a <canvas> that
        # shows the page, so the canvases are the pages. Selecting only those keeps out the hidden blob
        # <img>s, the series cover (/api/v2/image/...) and the comment avatars the generic filter let in.
        "title_strip": [r"(?i)\s*[-|–—·]\s*Kagane.*$"],
        "system_chrome": True,
        "selector": 'div[data-page] div[role="img"] canvas',   # the role=img div is mounted once the page is decoded
        "num_parent": "div[data-page]",   # canvases carry no number themselves
        "expected_js": "() => document.querySelectorAll('div[data-page]').length || null",
    },
    "mangapill.com": {
        "title_strip": [r"(?i)\s*[-|–—]\s*Manga\s*Pill.*$"],
        "selector": "img.js-page",          # lazy-loaded (data-src)
    },
    "mangatoon.mobi": {
        # Configured from a debug file. Episodes are vertical strips: <div class="pictures"> holds one
        # <img class="lazyload_img" data-src=...> per page (alt "<name> - Episode N - <index>"). The page's
        # own error handler retries a failed image on 3 other CDN hosts and then swaps in
        # /images/content_cover_default.png (the "MangaToon" cover): that placeholder is excluded here, and
        # pages that never loaded are downloaded directly from the CDN hosts afterwards (cdn_fallback).
        # The URL ids are not the chapter number, so it comes from the <title>. Locked episodes can't be downloaded.
        "title_strip": [r"(?i)\s*[-|–—]\s*Manga\s*Toon.*$"],
        "long_strip": True,
        "selector": '.pictures img.lazyload_img:not([src*="content_cover_default"])',
        "expected_js": "() => document.querySelectorAll('.pictures img.lazyload_img').length || null",
        "cdn_fallback": {
            "list_selector": ".pictures img.lazyload_img",
            "hosts": ["en-c-pic-aliyun.mangatoon.mobi", "en-c-pic-tencent.mangatoon.mobi",
                      "en-c-pic-tencent.itoon.org", "en.c.pic.mangatoon.mobi"],
        },
    },
    "drakecomic.net": {
        "title_strip": [r"(?i)\s*[-|–—]\s*Drake\s*(?:Scans|Comic).*$"],
        "url_chapter": r"/chapter/(\d+(?:\.\d+)?)",
        # Configured from a debug file. Next.js reader: pages are <img alt="Page N"> inside
        # [data-reader-stack] (one [data-page] wrapper each). Selecting the stack keeps out the
        # comment-section avatars and cosmetic SVGs that the generic size filter let through.
        "selector": "[data-reader-stack] img",
        "expected_js": "() => document.querySelectorAll('[data-reader-stack] [data-page]').length || null",
    },
    # ---- configured from debug files
    "mangago.me": {
        # title looks like "<n> Ch.1 Page 1 - Mangago"
        "title_strip": [r"\s*Page\s*\d+\s*[-|–—]\s*Mangago.*$"],
        "selector": "#pic_container img",
        "paged": {
            "count_js": "() => window.total_pages || null",
            "page_url": (r"/pg-\d+/?$", "/pg-{n}/"),
            # the page also preloads the next image, so pick this page's own <img id=pageN>
            "selector_tmpl": "#pic_container img#page{n}",
        },
    },
    "bato1.co.uk": {
        # login popups keep appearing; click any close button each step
        "dismiss": ['button[aria-label="Close" i]', '[data-bs-dismiss="modal"]',
                    '.modal .btn-close', '.modal button.close', 'button.close',
                    '[class*="modal"] [class*="close"]', '[class*="popup"] [class*="close"]'],
    },
    "en-thunderscans.com": {
        # MangaReader (WordPress) theme. title looks like "<name> Chapter 1 – Thunderscans EN".
        # ts_reader fills #readerarea with the page <img>s via JS; the theme's own
        # readerarea.svg placeholder is excluded. ts_reader mode "full": all page <img>s are in the DOM
        # at once, so eager stops the scroll as soon as they are collected (otherwise it scrolls the
        # whole ~280k px page for nothing).
        "title_strip": [r"\s*[-|–—]\s*Thunderscans.*$"],
        "selector": '#readerarea img:not([src$=".svg"])',
        "eager": True,
    },
    "coffeemanga.net": {
        "selector": "img.wp-manga-chapter-img",   # standard Madara theme reader
        "eager": True,
    },
    "webtoons.com": {
        "long_strip": True,   # slices are cut ~800x1100, so the page-shape check would say "paged"
        # Confirmed by a real run (107/107 pages). Vertical strip: every slice is an
        # <img class="_images"> in #_imageList that starts as a bg_transparency.png placeholder and
        # gets its real src (from data-url) when scrolled near, so placeholders are excluded.
        # The image host (pstatic.net) wants the webtoons.com referer; the downloader sends it.
        # Title: <title> is "<series> ... | WEBTOON"; the series name comes from the header link and
        # the number from ?episode_no= in the URL (episode titles are free text, not "Chapter N").
        "title_js": "() => { const a = document.querySelector('.subj_info a.subj, a.subj');"
                    " const t = a ? (a.getAttribute('title') || a.textContent || '').trim() : '';"
                    " return t || document.title.split('|')[0]; }",
        "title_strip": [r"\s*\|\s*WEBTOON.*$"],
        "url_chapter": r"episode_no=(\d+)",
        "selector": '#_imageList img._images:not([src*="bg_transparency"])',
        "expected_js": "() => document.querySelectorAll('#_imageList img._images').length || null",
        "eager": True,
        "dismiss": ["#onetrust-accept-btn-handler"],     # cookie banner
    },
}
DEFAULT_SITE: dict = {}
COMMON_STRIP = [r"^\s*Read\s+"]       # applied to every site's title first


def site_config(url: str) -> dict:
    host = urlparse(url).netloc.lower().removeprefix("www.")
    return SITES.get(host, DEFAULT_SITE)


def site_tag(url: str) -> str:
    """Filename-safe domain, used to tell debug files from different sites apart."""
    host = urlparse(url).netloc.lower().removeprefix("www.")
    return re.sub(r"[^a-z0-9.-]", "_", host) or "site"


def apply_site_query(url: str, cfg: dict) -> str:
    """Add any query params the site requires (e.g. ?source=user) if missing."""
    extra = cfg.get("query")
    if not extra:
        return url
    parts = urlparse(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    for k, v in extra.items():
        query.setdefault(k, v)
    return urlunparse(parts._replace(query=urlencode(query)))


# ---- supported-site registry (status shown by --sites / written to supported_sites.json)
#   working    : confirmed by a real run
#   configured : built from that site's debug file, not re-run yet
#   guess      : layout never seen; generic logic + best guesses
#   blocked    : a Cloudflare check the auto-click can't pass
SITE_INFO = {
    "mangadex.org": {"status": "working", "notes": "official API, no browser",
                     "example": "https://mangadex.org/chapter/ae0267af-0785-466b-bb80-fddf2b44abec"},
    "mangafire.to": {"status": "working",
                     "example": "https://mangafire.to/title/xjl3-seraph-of-the-end/chapter/7556773"},
    "mangadot.net": {"status": "working", "notes": "?source=user is added automatically",
                     "example": "https://mangadot.net/chapter/3245830"},
    "mangacherri.com": {"status": "working", "example": "https://mangacherri.com/read/48356"},
    "mgeko.cc": {"status": "working",
                 "example": "https://www.mgeko.cc/reader/en/bg73-the-demon-king-overrun-by-heroes-chapter-1-eng-li/"},
    "asurascans.com": {"status": "working",
                       "example": "https://asurascans.com/comics/the-hero-cannot-rest-7de80a82/chapter/1"},
    "mangaplus.shueisha.co.jp": {"status": "working",
                                 "notes": "free chapters only; ad pages are skipped",
                                 "example": "https://mangaplus.shueisha.co.jp/viewer/1028732"},
    "mangakatana.com": {"status": "working",
                        "example": "https://mangakatana.com/manga/three-sisters-in-love-with-you.27495/c1"},
    "weebcentral.com": {"status": "working",
                        "example": "https://weebcentral.com/chapters/01J76XZ7ZXH126VP07DVA1A0VR"},
    "atsu.moe": {"status": "working", "example": "https://atsu.moe/read/BwlMh/sP6nVF"},
    "comix.to": {"status": "working",
                 "example": "https://comix.to/title/l9vj2-the-demon-king-overrun-by-heroes/6024431-chapter-1"},
    "zazamanga.com": {"status": "working",
                      "example": "https://www.zazamanga.com/manga/after-ten-millennia-in-hell/chapter-1"},
    "toonkotsu.com": {"status": "working",
                      "notes": "Cloudflare; runs in the system Chrome (profile pool), check auto-clicked. Paged reader: pages flipped with ArrowRight",
                      "example": "https://toonkotsu.com/title/fbyayo-tensei-shitara-sainou-ga-atta-ken-isekai-itte-mo-doryoku-suru/1842221-chapter-1-1/1"},
    "mangaball.com": {"status": "working",
                      "example": "https://mangaball.com/chapter-detail/6b09110ece5f5d78ec6d36cc"},
    "mangahere.cc": {"status": "working", "notes": "one page per URL",
                     "example": "https://www.mangahere.cc/manga/zeikin_de_katta_hon/c001/1.html"},
    "fanfox.net": {"status": "working", "notes": "scroll-strip reader; page count from imagecount",
                   "example": "https://fanfox.net/manga/the_lazy_prince_becomes_a_genius/c001/1.html"},
    "m.fanfox.net": {"status": "working", "notes": "one page per URL",
                     "example": "https://m.fanfox.net/manga/regression_of_the_third_prince/c001/1.html"},
    "mangago.me": {"status": "working", "notes": "one page per URL (pg-N); count from total_pages",
                   "example": "https://www.mangago.me/read-manga/the_hunter_s_gonna_lay_low/uu/br_chapter-262519/pg-1/"},
    "bato1.co.uk": {"status": "working", "notes": "login popups are auto-closed",
                    "example": "https://bato1.co.uk/read/the-demon-maid-only-wants-to-be-bullied-by-the-villainess/chapter-1"},
    "en-thunderscans.com": {"status": "working", "notes": "MangaReader theme; reader images are JS-injected into #readerarea",
                            "example": "https://en-thunderscans.com/i-died-999999-times-infinite-level-up-with-invulnerability-skills-chapter-1/"},
    "coffeemanga.net": {"status": "working", "notes": "standard Madara reader",
                        "example": "https://coffeemanga.net/manga/nazbt5hgqf9mtrv/chapter-1/"},
    "webtoons.com": {"status": "working", "notes": "vertical strip (always Long Strip); chapter number from ?episode_no=",
                     "example": "https://www.webtoons.com/en/action/the-player-purge-when-the-world-becomes-a-game/episode-1/viewer?title_no=11672&episode_no=1"},
    # ---- new sites (GUESS)
    "manganato.gg": {"status": "working", "notes": "Cloudflare; runs in the system Chrome (profile pool), check auto-clicked", "example": "https://www.manganato.gg/manga/lore-olympus/chapter-280-1"},
    "nelomanga.net": {"status": "working", "notes": "same engine as manganato.gg; chapter links go to vegetamanga.com; runs in the system Chrome (profile pool)",
                      "example": "https://www.nelomanga.net/manga/lore-olympus/chapter-280-1"},
    "vegetamanga.com": {"status": "working", "notes": "same engine as manganato.gg; runs in the system Chrome (profile pool), check auto-clicked",
                        "example": "https://www.vegetamanga.com/manga/infinite-decryption-the-strongest-level-0/chapter-69"},
    "kagane.moe": {"status": "working", "notes": "Cloudflare; runs in the system Chrome (profile pool), check auto-clicked; pages are canvases in a virtualized scroll reader",
                   "example": "https://kagane.moe/series/overgeared-01a05dbc-ae30-7307-84ec-2cbc752e8ce1/reader/chapter-1-01a05ec4-67a8-70d5-ad63-35261ce06652"},
    "mangapill.com": {"status": "working", "example": "https://mangapill.com/chapters/2-11200000/one-piece-chapter-1200"},
    "mangatoon.mobi": {"status": "working", "notes": "vertical strip; failed images are re-fetched from the CDN hosts; locked (coin) episodes can't be downloaded; chapter number from the page title",
                       "example": "https://mangatoon.mobi/en/watch/785/1591"},
    "drakecomic.net": {"status": "working", "notes": "coin-locked chapters can't be downloaded",
                       "example": "https://drakecomic.net/series/comic/i-shall-seal-the-heavens/chapter/61"},
}


def _host(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def _search_status(domain: str) -> str:
    """manga_search.py's status for a domain. Imported lazily (manga_search imports this
    module, so a top-level import would be circular); 'unknown' if it can't be loaded."""
    try:
        from manga_search import site_cfg
    except Exception:
        return "unknown"
    return site_cfg(domain).get("status", "guess")


def _metadata_status(domain: str) -> str:
    """manga_metadata.py's status for a domain (lazy import, same reason as _search_status)."""
    try:
        from manga_metadata import site_meta_status
    except Exception:
        return "unknown"
    return site_meta_status(domain)


def supported_sites() -> list[dict]:
    """Every known site as a plain dict (the same shape supported_sites.json uses).
    status is {"download": ..., "search": ..., "metadata": ...}. Best speed score first
    (test_sites.py), then alphabetical; manga_search.py searches sites in this order."""
    out = []
    for domain in sorted(set(SITES) | set(SITE_INFO)):
        cfg, info = SITES.get(domain, {}), SITE_INFO.get(domain, {})
        mode = "api" if cfg.get("handler") else "paged" if cfg.get("paged") else "browser"
        out.append({"domain": domain, "mode": mode,
                    "status": {"download": info.get("status", "guess"),
                               "search": _search_status(domain),
                               "metadata": _metadata_status(domain)},
                    "score": site_score(domain),
                    "example": info.get("example"), "notes": info.get("notes", "")})
    out.sort(key=lambda r: (-r["score"], r["domain"]))
    return out


def site_status(url: str, kind: str = "download") -> str:
    """'working' / 'configured' / 'guess' / 'blocked', or 'generic' for unlisted sites.
    kind is "download" (this script), "search" (manga_search.py) or "metadata" (manga_metadata.py)."""
    host = _host(url)
    if host in SITES or host in SITE_INFO:
        if kind == "search":
            return _search_status(host)
        if kind == "metadata":
            return _metadata_status(host)
        return SITE_INFO.get(host, {}).get("status", "guess")
    return "generic"


def is_supported(url: str) -> bool:
    """True if this domain has a config (unlisted sites may still work generically)."""
    host = _host(url)
    return host in SITES or host in SITE_INFO


def write_sites_file(path: str | Path = "supported_sites.json") -> Path:
    path = Path(path)
    payload = {"generated_by": "manga_dl.py --write-sites",
               "updated": time.strftime("%Y-%m-%d"),
               "status_note": "status.download = manga_dl.py, status.search = manga_search.py, "
                              "status.metadata = manga_metadata.py",
               "status_meaning": {
                   "working": "confirmed by a real run",
                   "configured": "built from a debug file, not re-run yet",
                   "guess": "layout never seen; generic logic + guesses",
                   "blocked": "Cloudflare check the auto-click can't pass",
                   "generic": "(not listed) unlisted sites use the generic logic",
                   "unknown": "(search/metadata only) that script could not be loaded"},
               # speed scores live only in site_scores.json (test_sites.py); keep them out of this file
               "sites": sorted(({k: v for k, v in r.items() if k != "score"} for r in supported_sites()),
                               key=lambda r: r["domain"])}
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


# ---- in-page JavaScript -----------------------------------------------------
# Finds the element that actually scrolls (reader container or the window) and
# scrolls it one tick. Returns progress info.
JS_SCROLL = r"""
(arg) => {
  const [fraction, fixed] = Array.isArray(arg) ? arg : [arg, 0];   // fixed = px per tick (0: use fraction)
  let best = null, bestH = 0;
  for (const el of document.querySelectorAll('*')) {
    const cs = getComputedStyle(el);
    if ((cs.overflowY === 'auto' || cs.overflowY === 'scroll') &&
        el.scrollHeight > el.clientHeight + 200 && el.scrollHeight > bestH) {
      best = el; bestH = el.scrollHeight;
    }
  }
  const useWin = !best || document.documentElement.scrollHeight >= bestH;
  const sc = useWin ? document.scrollingElement : best;
  const step = fixed || Math.max(200, (useWin ? window.innerHeight : sc.clientHeight) * fraction);
  // jump instantly: with CSS "scroll-behavior: smooth" every assignment only starts an eased animation
  // and the next tick re-targets it, so the page crawls ~200px per tick whatever the step is
  const html = document.documentElement, prevSB = [sc.style.scrollBehavior, html.style.scrollBehavior];
  sc.style.scrollBehavior = 'auto'; html.style.scrollBehavior = 'auto';
  sc.scrollTop = sc.scrollTop + step;
  sc.style.scrollBehavior = prevSB[0]; html.style.scrollBehavior = prevSB[1];
  const atBottom = sc.scrollTop + sc.clientHeight >= sc.scrollHeight - 5;
  const el = useWin ? 'window' : (sc.tagName.toLowerCase() + (sc.className ? '.' + String(sc.className).trim().split(/\s+/).join('.') : ''));
  return {atBottom, height: sc.scrollHeight, top: sc.scrollTop, client: sc.clientHeight, step, el};
}
"""

# Paged (Swiper) readers only render the slides near the current one, so we have to
# flip through them. Advances one slide via the Swiper instance; returns null if the
# page has no Swiper (then we fall back to scrolling).
JS_SWIPER_NEXT = r"""
() => {
  const el = document.querySelector('.swiper');
  const sw = el && el.swiper;
  if (!sw) return null;
  if (!sw.isEnd) sw.slideNext(0);
  return {atBottom: sw.isEnd, top: sw.activeIndex, height: sw.slides.length};
}
"""

# True once every <img> in the active Swiper slide has finished loading.
JS_ACTIVE_LOADED = r"""
() => {
  const s = document.querySelector('.swiper-slide-active');
  if (!s) return true;
  return [...s.querySelectorAll('img')].every(i => i.complete && i.naturalWidth > 0);
}
"""

# True once every image currently in the viewport has finished loading.
JS_VIEWPORT_LOADED = r"""
() => [...document.images].every(i => {
  const r = i.getBoundingClientRect();
  if (r.bottom < 0 || r.top > innerHeight || r.width < 50) return true;
  return i.complete && !/\/(loading|spinner|placeholder)[^\/]*$/i.test((i.currentSrc || i.src).split('?')[0]);
})
"""

# True once the page's main image (one-page-per-URL readers) has really loaded.
JS_MAIN_LOADED = r"""
(sel) => {
  const i = document.querySelector(sel);
  return !!i && i.complete && i.naturalWidth > 0 && !/loading|spinner/i.test(i.currentSrc || i.src);
}
"""

# Page count the reader itself reports (progress bar), used to verify we got everything.
JS_EXPECTED = r"""
() => {
  const p = document.querySelector('.reader-progress');
  const v = p && parseInt(p.getAttribute('aria-valuemax'), 10);
  return v || null;
}
"""

# Clicks the first visible element matching each selector (popups, login modals...).
JS_DISMISS = r"""
(selectors) => {
  let n = 0;
  for (const s of selectors) {
    let list = [];
    try { list = document.querySelectorAll(s); } catch (e) { continue; }
    for (const el of list) {
      const r = el.getBoundingClientRect();
      if (r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden') {
        el.click(); n++; break;
      }
    }
  }
  return n;
}
"""

# Collects large, fully-loaded <img>/<canvas> elements, skipping keys already
# collected. Images are read in-page via fetch(); if that fails (CORS, or a blob: URL
# the site already revoked) the decoded image is drawn onto a canvas instead; if the
# canvas is tainted (cross-origin), b64 stays null and Python downloads src.
JS_COLLECT = r"""
async ([minSide, selector, known, group, numSel]) => {
  const PLACEHOLDER = /\/(loading|spinner|placeholder)[^\/]*$/i;
  const knownSet = new Set(known);
  const out = [];
  const toB64 = (blob) => new Promise((res) => {
    const r = new FileReader();
    r.onloadend = () => res(r.result.split(',')[1]);
    r.readAsDataURL(blob);
  });
  const numOf = (el) => {
    if (numSel) {   // per-site: page number lives on an ancestor wrapper (e.g. div[data-page])
      const p = el.closest(numSel);
      const v = p && (p.getAttribute('data-page') || p.getAttribute('data-number'));
      if (v) return v;
    }
    const numEl = el.closest('[data-number]');
    let num = numEl ? numEl.getAttribute('data-number') : null;
    if (!num && el.getAttribute('data-page')) num = el.getAttribute('data-page');
    if (!num) {
      const m = (el.getAttribute('alt') || '').match(/(\d+)\s*$/);
      if (m) num = m[1];
    }
    if (!num) {
      const m = (el.id || '').match(/^page(\d+)$/);
      if (m) num = m[1];
    }
    return num;
  };
  for (const el of document.querySelectorAll(selector || 'canvas, img')) {
    try {
      const num = numOf(el);
      // position of the page (or of its spread container) + order inside the container
      const g = group ? el.closest(group) : null;
      const y = (g || el).getBoundingClientRect().top + window.scrollY;
      const sub = g ? [...g.querySelectorAll(selector || 'img')].indexOf(el) : 0;
      if (el.tagName === 'CANVAS') {
        if (el.width < minSide || el.height < minSide) continue;
        if (numSel) {   // canvas is drawn from the page's <img>: wait until that has loaded
          const w = el.closest(numSel), im = w && w.querySelector('img');
          if (im && !im.complete) continue;
          // the page's own labels must agree with its wrapper number (a recycled element that
          // still shows another page is skipped now and collected again once it has settled)
          const wn = w && (w.getAttribute('data-page') || w.getAttribute('data-number'));
          let bad = false;
          for (const l of w ? w.querySelectorAll('img[alt], [role="img"][aria-label]') : []) {
            const m = (l.getAttribute('alt') || l.getAttribute('aria-label') || '').match(/(\d+)\s*$/);
            if (m && wn && m[1] !== wn) bad = true;
          }
          if (bad) continue;
          // still being drawn (e.g. tiles painted one by one)? two reads a moment apart must match
          const a1 = el.toDataURL('image/png');
          await new Promise((r) => setTimeout(r, 150));
          if (el.toDataURL('image/png') !== a1) continue;
        }
        if (num && knownSet.has('n' + num)) continue;
        const url = el.toDataURL('image/png');
        const key = num ? 'n' + num : 'c' + url.length + ':' + url.slice(-80);
        if (knownSet.has(key)) continue;
        out.push({key, num, y, sub, ext: 'png', src: null, b64: url.split(',')[1]});
      } else {
        if (!el.complete || el.naturalWidth < Math.max(minSide, 1) ||
            el.naturalHeight < Math.max(minSide, 1)) continue;
        const src = el.currentSrc || el.src;
        if (!src || src.startsWith('data:')) continue;
        if (PLACEHOLDER.test(src.split('?')[0])) continue;   // lazy-load placeholder, not a page
        const key = num ? 'n' + num : src;
        if (knownSet.has(key)) continue;
        let ext = (src.split('?')[0].split('.').pop() || 'jpg').toLowerCase();
        if (!/^[a-z0-9]{2,4}$/.test(ext)) ext = 'jpg';
        ext = ext.replace('jpeg', 'jpg');
        let b64 = null;
        try {
          const blob = await (await fetch(src)).blob();
          if (blob.type.startsWith('image/')) {
            ext = blob.type.split('/')[1].replace('jpeg', 'jpg');
            b64 = await toB64(blob);
          }
        } catch (e) { /* CORS, or a blob: URL the site already revoked */ }
        if (!b64) {  // draw the decoded image instead (works for blob:/same-origin)
          try {
            const c = document.createElement('canvas');
            c.width = el.naturalWidth; c.height = el.naturalHeight;
            c.getContext('2d').drawImage(el, 0, 0);
            b64 = c.toDataURL('image/png').split(',')[1];
            ext = 'png';
          } catch (e) { /* tainted canvas: Python downloads src instead */ }
        }
        out.push({key, num, y, sub, ext, src, b64});
      }
    } catch (e) { /* tainted canvas etc. */ }
  }
  return out;
}
"""

# Compact description of everything that matters for writing a site config: every
# image/canvas (class, alt, data-*, size, position, parents), plus visible fixed
# overlays (popups) and their close buttons.
JS_DESCRIBE = r"""
() => {
  const sizeOf = (el) => { const r = el.getBoundingClientRect();
    return Math.round(r.width) + 'x' + Math.round(r.height) + '@' + Math.round(r.top + scrollY); };
  const name = (el) => el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') +
    (typeof el.className === 'string' && el.className.trim()
      ? '.' + el.className.trim().split(/\s+/).slice(0, 3).join('.') : '');
  const chain = (el) => { const o = []; let p = el.parentElement;
    for (let i = 0; i < 4 && p; i++, p = p.parentElement) o.push(name(p)); return o.join(' < '); };
  const skip = new Set(['src', 'srcset', 'style', 'class', 'alt', 'id', 'width', 'height',
                        'loading', 'decoding', 'sizes', 'crossorigin']);
  const attrs = (el) => [...el.attributes].filter(a => !skip.has(a.name))
    .map(a => a.name + '=' + String(a.value).slice(0, 70)).join(' ');
  const images = [...document.images].slice(0, 400).map((el, i) =>
    `[${i}] ${name(el)} nat=${el.naturalWidth}x${el.naturalHeight} box=${sizeOf(el)} ` +
    `alt="${(el.alt || '').slice(0, 60)}" ${attrs(el)} src=${(el.currentSrc || el.src || '').slice(0, 150)} ` +
    `| ${chain(el)}`);
  const canvases = [...document.querySelectorAll('canvas')].slice(0, 100).map((el, i) =>
    `[${i}] ${name(el)} ${el.width}x${el.height} box=${sizeOf(el)} ${attrs(el)} | ${chain(el)}`);
  const overlays = [...document.querySelectorAll('body *')].filter(el => {
    const cs = getComputedStyle(el);
    return cs.position === 'fixed' && el.offsetWidth > 150 && el.offsetHeight > 100 &&
           cs.display !== 'none' && cs.visibility !== 'hidden';
  }).slice(0, 15).map(el => {
    const closers = [...el.querySelectorAll('button, a, [role=button], svg, i, span')].filter(b =>
      /close|dismiss|cancel|×|✕/i.test((b.getAttribute('aria-label') || '') + ' ' +
        (b.className && b.className.baseVal !== undefined ? b.className.baseVal : b.className) +
        ' ' + (b.textContent || '').trim().slice(0, 12))).slice(0, 4).map(name);
    return `${name(el)} box=${sizeOf(el)} text="${(el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 80)}" ` +
           `closers=[${closers.join(', ')}]`;
  });
  return {images, canvases, overlays};
}
"""


# ---- titles -----------------------------------------------------------------
def sanitize(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", name)
    return re.sub(r"\s+", " ", name).strip(" .") or "chapter"


def clean_title(raw: str, patterns: list[str]) -> str:
    for p in COMMON_STRIP + list(patterns):
        raw = re.sub(p, "", raw, flags=re.I)
    return sanitize(raw)


# Greedy name so the LAST "Chapter N" wins; anything after the number is dropped.
CHAPTER_RE = re.compile(
    r"^(?P<name>.*)\b(?:chapter|chap\.?|ch\.?)[\s\-–—:.#]*(?P<num>\d+(?:\.\d+)?)", re.I)
URL_CHAPTER_RE = re.compile(r"chapter[-_/](\d+(?:[-_.]\d+)?)", re.I)
SEPARATORS = " -–—:|·•"


def pad_number(num: str, digits: int) -> str:
    whole, _, frac = num.partition(".")
    whole = whole.lstrip("0").rjust(digits, "0") if whole.strip("0") else "0" * digits
    return f"{whole}.{frac}" if frac else whole


def pad_chapter(num: str) -> str:
    return pad_number(num, CHAPTER_DIGITS)


def pad_volume(num: str) -> str:
    return pad_number(num, VOLUME_DIGITS)


# A title ends in "Chapter N" / "Volume N"; the series name before it is not used in the file name.
FILE_NUM_RE = re.compile(r"(?:^|\s-\s)(?P<kind>chapter|volume)\s+(?P<num>\d+(?:\.\d+)?)\s*$", re.I)
VOLUME_RE = re.compile(
    r"^(?P<name>.*)\b(?:volume|vol\.?)[\s\-–—:.#]*(?P<num>\d+(?:\.\d+)?)\s*$", re.I)


def file_stem(title: str) -> str:
    """'Series - Chapter 001' -> 'Chapter 001', 'Series - Volume 03' -> 'Volume 03', 12.5 -> 'Chapter 012.5'.
    A title with neither (a oneshot) is kept as it is."""
    m = FILE_NUM_RE.search(title)
    if not m:
        return title
    if m["kind"].lower() == "volume":
        return f"Volume {pad_volume(m['num'])}"
    return f"Chapter {pad_chapter(m['num'])}"


def normalize_title(cleaned: str, url: str = "") -> str:
    """Return '{title} - Chapter {NN}' whatever separator the site used."""
    m = CHAPTER_RE.match(cleaned)
    if m:
        name = m["name"].rstrip(SEPARATORS)
        num = m["num"]
        if not name:   # "Chapter 1 - <name> - <site>": take the first segment after it
            rest = cleaned[m.end():].lstrip(SEPARATORS)
            name = re.split(r"\s+[-|–—]\s+", rest)[0].strip()
    else:
        vm = VOLUME_RE.match(cleaned)        # "<name> Vol. 3": a volume, not a chapter
        if vm and vm["name"].rstrip(SEPARATORS):
            return sanitize(f"{vm['name'].rstrip(SEPARATORS)} - Volume {pad_volume(vm['num'])}")
        um = URL_CHAPTER_RE.search(url)      # fallback: chapter number from the URL
        if not um:
            return cleaned
        name, num = cleaned.rstrip(SEPARATORS), re.sub(r"[-_]", ".", um[1])
    if not name:
        return cleaned
    return sanitize(f"{name} - Chapter {pad_chapter(num)}")


def build_title(cleaned: str, cfg: dict, url: str = "") -> str:
    """Site-specific title pattern first, then the generic 'Chapter N' logic."""
    tp = cfg.get("title_pattern")
    m = re.match(tp, cleaned) if tp else None
    if m:
        return sanitize(f"{m['name'].strip()} - Chapter {pad_chapter(m['num'])}")
    uc = cfg.get("url_chapter")
    if uc and not CHAPTER_RE.match(cleaned):   # title has no chapter: read it from the URL
        um = re.search(uc, url)
        if um:
            return sanitize(f"{cleaned} - Chapter {pad_chapter(um[1])}")
    return normalize_title(cleaned, url)


# ---- long-strip detection from the page images themselves ---------------------------------------
# A series' site type / genres can't tell a vertical-scroll webtoon from paged manga (many Japanese
# series are published as full-colour strips). The page shapes can: strip pages are very tall
# (height/width ~5-15), manga pages are ~1.4. The median is used so a notice page at the start or a
# credits page at the end can't tip the result. Only the image headers are read (no Pillow needed).
LONG_STRIP_RATIO = 3.0
_IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif")


def image_size(d: bytes) -> tuple[int, int] | None:
    """(width, height) from the header bytes of a PNG / JPEG / WebP / GIF, else None."""
    try:
        if d[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", d[16:24])
        if d[:4] == b"GIF8":
            return struct.unpack("<HH", d[6:10])
        if d[:4] == b"RIFF" and d[8:12] == b"WEBP":
            kind = d[12:16]
            if kind == b"VP8 ":
                return struct.unpack("<HH", d[26:30])[0] & 0x3FFF, struct.unpack("<HH", d[26:30])[1] & 0x3FFF
            if kind == b"VP8L":
                bits = struct.unpack("<I", d[21:25])[0]
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            if kind == b"VP8X":
                return int.from_bytes(d[24:27], "little") + 1, int.from_bytes(d[27:30], "little") + 1
        if d[:2] == b"\xff\xd8":
            i = 2
            while i + 9 < len(d):
                if d[i] != 0xFF:
                    i += 1
                    continue
                m = d[i + 1]
                if m == 0xFF:
                    i += 1
                    continue
                if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
                    i += 2
                    continue
                if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
                    h, w = struct.unpack(">HH", d[i + 5:i + 9])
                    return w, h
                i += 2 + struct.unpack(">H", d[i + 2:i + 4])[0]
    except struct.error:
        pass
    return None


def cbz_page_shape(cbz_path: str | Path) -> tuple[bool, float, int]:
    """(is_long_strip, median height/width, pages measured) for the images in a .cbz."""
    ratios = []
    with zipfile.ZipFile(cbz_path) as zf:
        for name in zf.namelist():
            if name.lower().endswith(_IMG_EXT):
                with zf.open(name) as f:
                    size = image_size(f.read(262144))
                if size and size[0] > 0 and size[1] > 0:
                    ratios.append(size[1] / size[0])
    if not ratios:
        return False, 0.0, 0
    med = statistics.median(ratios)
    return med >= LONG_STRIP_RATIO, med, len(ratios)


# ---- ComicInfo.xml (series info inside each .cbz; Komga / Kavita read it) ------------------------
LANGUAGE_ISO = ""                                  # e.g. "en" to add <LanguageISO>; empty = leave out


def chapter_number_text(num: str | None) -> str:
    """'01' -> '1', '12.50' -> '12.5', '' / None -> ''."""
    if not num:
        return ""
    m = re.match(r"\s*(\d+)(?:[.,-](\d+))?", str(num))
    if not m:
        return ""
    whole, frac = str(int(m[1])), (m[2] or "").rstrip("0")
    return f"{whole}.{frac}" if frac else whole


def load_series_info(path: str | Path) -> dict:
    """Series info written by manga_metadata.py --json (uses its "merged" entry) or a flat dict."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data.get("merged", data) if isinstance(data, dict) else {}


def comicinfo_xml(info: dict, number: str | None = None, series: str = "",
                  long_strip: bool = False, volume: str = "", site: str = "") -> bytes:
    """ComicInfo.xml bytes for one chapter. `info` keys: name, genres (list), description,
    authors (list), artists (list), year. Empty values are left out. `site` = the site this
    chapter was downloaded from; it wins over info["site"] (where the series info came from)."""
    def clean(t) -> str:
        return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(t or "")).strip()

    genres = [clean(g) for g in info.get("genres") or [] if clean(g)]
    year = clean(info.get("year"))
    summary = clean(info.get("description"))
    site = clean(site) or clean(info.get("site"))  # download site, else the site the series info came from
    if site:
        summary = f"{summary}\n\nsource: {site}" if summary else f"source: {site}"
    root = ET.Element("ComicInfo", {"xmlns:xsd": "http://www.w3.org/2001/XMLSchema",
                                    "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance"})
    fields = [
        ("Series", clean(info.get("name")) or clean(series)),
        ("Number", chapter_number_text(number)),
        ("Volume", chapter_number_text(volume)),
        ("Summary", summary),
        ("Genre", ", ".join(genres)),
        ("Writer", ", ".join(clean(a) for a in info.get("authors") or [] if clean(a))),
        ("Penciller", ", ".join(clean(a) for a in info.get("artists") or [] if clean(a))),
        ("Year", year if re.fullmatch(r"\d{4}", year) else ""),
        ("LanguageISO", LANGUAGE_ISO),
    ]
    for tag, value in fields:
        if value:
            ET.SubElement(root, tag).text = value
    ET.indent(root, space="  ")
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="utf-8") + b"\n"


def add_comicinfo(cbz_path: str | Path, info: dict, number: str | None = None,
                  long_strip: bool = False, site: str = "") -> bool:
    """Put a ComicInfo.xml into an existing .cbz (replacing an old one). The chapter number comes
    from `number`, else from the file name ('Chapter 012.5.cbz'); 'Volume 03.cbz' sets <Volume>
    instead. The series comes from info["name"]. False if there is no info."""
    cbz_path = Path(cbz_path)
    if not info or not (info.get("name") or info.get("description") or info.get("genres")):
        return False
    m = FILE_NUM_RE.search(cbz_path.stem)
    is_volume = bool(m) and m["kind"].lower() == "volume"
    series = "" if m else cbz_path.stem        # the file name has no series name any more
    xml = comicinfo_xml(info, number or ("" if (is_volume or not m) else m["num"]), series, long_strip,
                        volume=m["num"] if is_volume else "", site=site)
    _put_comicinfo(cbz_path, xml)
    return True


def _put_comicinfo(cbz_path: Path, xml: bytes) -> None:
    """Write xml as ComicInfo.xml inside the .cbz, replacing an old one."""
    with zipfile.ZipFile(cbz_path) as zf:
        had_old = "ComicInfo.xml" in zf.namelist()
    if not had_old:
        with zipfile.ZipFile(cbz_path, "a", zipfile.ZIP_STORED) as zf:
            zf.writestr("ComicInfo.xml", xml)
        return
    tmp = cbz_path.with_suffix(".cbz.tmp")
    with zipfile.ZipFile(cbz_path) as src, zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as dst:
        for item in src.infolist():
            if item.filename != "ComicInfo.xml":
                dst.writestr(item, src.read(item.filename))
        dst.writestr("ComicInfo.xml", xml)
    tmp.replace(cbz_path)


def _set_tag(xml: str, tag: str, value: str, after: str = "Series") -> str:
    """Set <tag>value</tag> in a ComicInfo.xml text (replace, insert, or remove when value is empty);
    everything else in the file is left exactly as it was."""
    from xml.sax.saxutils import escape
    rx = re.compile(rf"[ \t]*<{tag}>.*?</{tag}>[ \t]*\n?|[ \t]*<{tag}\s*/>[ \t]*\n?", re.S)
    new = f"  <{tag}>{escape(value)}</{tag}>\n" if value else ""
    if rx.search(xml):
        return rx.sub(lambda _m: new, xml, count=1)
    if not new:
        return xml
    m = re.search(rf"</{after}>[ \t]*\n?", xml)
    if m:
        return xml[:m.end()] + (new if m.group(0).endswith("\n") else "\n" + new) + xml[m.end():]
    i = xml.rfind("</ComicInfo>")
    return xml[:i] + new + xml[i:] if i >= 0 else xml


def clone_comicinfo(cbz_path: str | Path, template_cbz: str | Path, number: str | None = None,
                    site: str = "") -> bool:
    """Copy the ComicInfo.xml of an existing chapter (template_cbz) into cbz_path, changing only the
    chapter <Number> (or <Volume> for a 'Volume NN.cbz') and the 'source: <site>' line at the end of
    <Summary>. False if the template has no ComicInfo.xml."""
    from xml.sax.saxutils import escape, unescape
    cbz_path = Path(cbz_path)
    with zipfile.ZipFile(template_cbz) as zf:
        if "ComicInfo.xml" not in zf.namelist():
            return False
        xml = zf.read("ComicInfo.xml").decode("utf-8")
    m = FILE_NUM_RE.search(cbz_path.stem)
    is_volume = bool(m) and m["kind"].lower() == "volume"
    num = chapter_number_text(number or (m["num"] if m else ""))
    if is_volume:
        xml = _set_tag(xml, "Number", "")
        xml = _set_tag(xml, "Volume", num, after="Number")
    elif num:
        xml = _set_tag(xml, "Number", num)
    if site:
        sm = re.search(r"<Summary>(.*?)</Summary>", xml, re.S)
        if sm:
            text = unescape(sm.group(1))
            if re.search(r"(?m)^source:[^\n]*$", text):
                text = re.sub(r"(?m)^source:[^\n]*$", lambda _m: f"source: {site}", text)
            else:
                text = f"{text}\n\nsource: {site}" if text.strip() else f"source: {site}"
            xml = xml[:sm.start(1)] + escape(text) + xml[sm.end(1):]
        else:
            xml = _set_tag(xml, "Summary", f"source: {site}", after="Number")
    _put_comicinfo(cbz_path, xml.encode("utf-8"))
    return True


# ---- MangaDex (official API, no browser needed) -----------------------------
MD_API = "https://api.mangadex.org"
# MangaDex asks API clients to send an honest, descriptive User-Agent (a spoofed
# browser one can get blocked).
API_UA = "manga_dl/1.0 (personal chapter archiver)"


def _http_get(url: str, tries: int = 3) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": API_UA, "Accept": "*/*"})
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403, 404):   # retrying won't help; show why
                raise RuntimeError(
                    f"HTTP {e.code} from {url}\n{e.read()[:300].decode(errors='replace')}") from e
            if attempt == tries - 1:
                raise
            time.sleep(1.5 * (attempt + 1))
        except Exception:
            if attempt == tries - 1:
                raise
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("unreachable")


def _api_json(url: str) -> dict:
    body = _http_get(url)
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        raise RuntimeError(
            f"Expected JSON from {url} but got {len(body)} bytes:\n"
            f"{body[:300].decode(errors='replace')!r}") from None


def mangadex_title(info: dict) -> str:
    """Build '{manga} - Chapter {NN}' from a /chapter/{id}?includes[]=manga response."""
    attrs = info["attributes"]
    manga = ""
    for rel in info.get("relationships", []):
        if rel.get("type") == "manga":
            titles = (rel.get("attributes") or {}).get("title") or {}
            manga = titles.get("en") or next(iter(titles.values()), "")
    manga = manga or attrs.get("title") or "MangaDex"
    num = attrs.get("chapter")
    if num:
        return sanitize(f"{manga} - Chapter {pad_chapter(num)}")
    return sanitize(f"{manga} - {attrs.get('title') or 'Oneshot'}")  # oneshots have no number


def download_mangadex(url: str, out_dir: str | Path = ".", debug: bool = False, **_) -> Path:
    m = re.search(r"/chapter/([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})", url, re.I)
    if not m:
        raise ValueError("Couldn't find a chapter id in that MangaDex URL")
    cid = m[1]
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    info = _api_json(f"{MD_API}/chapter/{cid}?includes%5B%5D=manga")["data"]
    if info["attributes"].get("externalUrl"):
        raise RuntimeError("This chapter is hosted externally, so MangaDex has no pages to download.")
    title = mangadex_title(info)

    server = _api_json(f"{MD_API}/at-home/server/{cid}")
    base, ch = server["baseUrl"], server["chapter"]
    files = ch["data"]                      # full quality; "dataSaver" would be smaller
    width = max(3, len(str(len(files))))

    cbz_path = out_dir / f"{file_stem(title)}.cbz"
    with zipfile.ZipFile(cbz_path, "w", zipfile.ZIP_STORED) as zf:
        for i, name in enumerate(files, 1):
            data = _http_get(f"{base}/data/{ch['hash']}/{name}")
            zf.writestr(f"{i:0{width}d}.{name.rsplit('.', 1)[-1].lower()}", data)
            if debug:
                print(f"page {i}/{len(files)}", file=sys.stderr)

    print(f"{len(files)} pages -> {cbz_path}")
    return cbz_path


HANDLERS = {"mangadex": download_mangadex}


# ---- Cloudflare -------------------------------------------------------------
def _cf_blocked(page) -> bool:
    try:
        t = (page.title() or "").lower()
    except Exception:
        return True   # mid-navigation: the challenge is probably redirecting
    if t.startswith("just a moment") or "attention required" in t or "checking your browser" in t:
        return True
    # a check shown as a pop-up over the real page (comix.to: <div class="wafcap"> with a Cloudflare
    # Turnstile iframe): the title is already the real one, but nothing loads until it is passed
    try:
        return bool(page.evaluate(
            "() => { const f = document.querySelector('.wafcap__frame, .wafcap iframe');"
            " if (!f) return false; const r = f.getBoundingClientRect();"
            " return r.width > 0 && r.height > 0; }"))
    except Exception:
        return False


def _cf_click_box(page) -> bool:
    """Click the Cloudflare Turnstile checkbox (by coordinates: the widget is an iframe whose
    inside can't be reached with selectors). True if a checkbox was found and clicked."""
    for fr in page.frames:
        if "challenges.cloudflare.com" not in fr.url:
            continue
        try:
            el = fr.frame_element()
            el.scroll_into_view_if_needed(timeout=1500)
            box = el.bounding_box()
        except Exception:
            continue
        if not box or box["width"] < 50 or box["height"] < 20:
            continue
        x, y = box["x"] + min(30.0, box["width"] / 4), box["y"] + box["height"] / 2
        try:
            page.bring_to_front()                          # tabs share one Chrome: this one must be in front
            page.mouse.move(x - 80, y + 25, steps=8)      # approach like a hand would
            page.mouse.move(x, y, steps=12)
            page.wait_for_timeout(300)
            page.mouse.click(x, y)
            return True
        except Exception:
            return False
    return False


def wait_for_cloudflare(page, headed: bool = False) -> None:
    """Wait out a Cloudflare 'Just a moment...' check by clicking its checkbox ourselves, again every
    few seconds (the widget can appear late). Raises if it still won't clear after CF_WAIT seconds.
    `headed` is only kept so old callers still work."""
    if not _cf_blocked(page):
        return
    print("Cloudflare check: clicking the box automatically...", file=sys.stderr)
    t0 = time.time()
    clicks, last = 0, -99.0
    while _cf_blocked(page) and time.time() - t0 < CF_WAIT:
        now = time.time() - t0
        if clicks < 6 and now - last >= 6:
            if _cf_click_box(page):
                clicks += 1
                last = now
        page.wait_for_timeout(1000)
    if _cf_blocked(page):
        raise RuntimeError(
            "Blocked by a Cloudflare check the auto-click could not pass"
            + (f" (clicked the box {clicks}x)" if clicks else " (no checkbox appeared)")
            + ". Run it again; add --headed to watch what the browser shows.")
    page.wait_for_timeout(1500)   # let the real page settle after the redirect


def settle_page(page, quiet: float = 2.5, limit: float = 25.0) -> bool:
    """Wait until the page stops navigating: its URL unchanged and loaded for `quiet` seconds.
    Some sites redirect after the first load (nelomanga.net -> vegetamanga.com, or a reload right
    after a Cloudflare check), which destroys the page's JS context in the middle of a read."""
    t0 = last_change = time.time()
    last = None
    while time.time() - t0 < limit:
        try:
            cur = page.url
            page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:
            cur = None
        if cur != last:
            last, last_change = cur, time.time()
        elif cur and time.time() - last_change >= quiet:
            return True
        page.wait_for_timeout(300)
    return False


def _nav_error(e: Exception) -> bool:
    m = str(e)
    return "context was destroyed" in m or "most likely because of a navigation" in m \
        or "Target closed" in m and "navigat" in m


def make_nav_safe(page) -> None:
    """page.evaluate / page.title retry after the page navigated under them (waits for it to settle)."""
    orig_eval, orig_title = page.evaluate, page.title

    def retry(fn):
        def wrapper(*a, **k):
            for _ in range(8):
                try:
                    return fn(*a, **k)
                except Exception as e:
                    if not _nav_error(e):
                        raise
                    settle_page(page, quiet=1.5, limit=20)
            return fn(*a, **k)
        return wrapper
    page.evaluate, page.title = retry(orig_eval), retry(orig_title)


# ---- main download ----------------------------------------------------------
def download_chapter(url: str, out_dir: str | Path = ".", headed: bool = False,
                     debug: bool = False, profile=None) -> Path:
    """Download one chapter to out_dir as a .cbz and return its path. (`profile` is ignored: it is
    only still accepted so old callers keep working; browser profiles now come from cf_pool.)"""
    holder: dict = {}
    try:
        return _download_chapter(url, out_dir, headed, debug, holder)
    finally:
        lease = holder.pop("lease", None)      # an error left the browser slot taken: give it back
        if lease:
            lease.release()


def _download_chapter(url: str, out_dir, headed: bool, debug: bool, holder: dict) -> Path:
    url = url.strip().strip("'\"")          # tolerate quotes that slipped through the shell
    cfg = site_config(url)
    if cfg.get("handler"):                 # API-based site: no browser needed
        return HANDLERS[cfg["handler"]](url, out_dir, debug=debug)
    url = apply_site_query(url, cfg)
    selector = cfg.get("selector")  # optional CSS selector limiting which images count
    min_side = 0 if selector else MIN_SIDE
    dismiss = cfg.get("dismiss") or []
    paged = cfg.get("paged")
    eager = bool(cfg.get("eager"))
    tag = site_tag(url)
    parts = urlparse(url)
    referer = f"{parts.scheme}://{parts.netloc}/"
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    net_images: dict[str, tuple[str, bytes]] = {}  # fallback: sniffed responses

    t_begin = time.time()

    def stage(msg: str) -> None:
        if debug:
            print(f"[stage {time.time() - t_begin:5.1f}s] {msg}", file=sys.stderr, flush=True)

    with sync_playwright() as pw:
        lease = None
        if cfg.get("system_chrome"):          # Cloudflare loops on Playwright's Chromium: use the system Chrome
            try:                              # from the profile pool; our own tab in a shared or fresh browser
                lease = cf_pool.acquire(headed)
                holder["lease"] = lease
                browser = pw.chromium.connect_over_cdp(lease.cdp)
                ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                page = ctx.new_page()
                if not headed:
                    page.set_viewport_size(VIEWPORT)      # tall viewport: scrolling readers load more per step
            except Exception as e:
                print(f"      (system Chrome not used: {e}; falling back to Playwright's Chromium)", file=sys.stderr)
                if lease:
                    lease.release()
                lease = None
                holder.pop("lease", None)
        if lease:
            pass
        else:
            browser = pw.chromium.launch(headless=not headed, args=BROWSER_ARGS)
            ctx = browser.new_context(user_agent=UA, viewport=VIEWPORT)
            page = ctx.new_page()
        if not lease:                         # real Chrome has no webdriver flag to hide
            ctx.add_init_script(HIDE_WEBDRIVER)

        def on_response(resp):
            try:
                ctype = resp.headers.get("content-type", "")
                if ctype.startswith("image/") and resp.status == 200:
                    body = resp.body()
                    if len(body) > 20_000:
                        net_images[resp.url] = (ctype.split("/")[1].replace("jpeg", "jpg"), body)
            except Exception:
                pass

        page.on("response", on_response)
        stage("browser ready, opening the chapter")
        make_nav_safe(page)
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(2000)
        stage("page opened")
        wait_for_cloudflare(page, headed)
        stage("cloudflare check passed")
        ok_settled = settle_page(page)    # a redirect / reload after the check must finish first
        wait_for_cloudflare(page, headed) # ... and it may land on another check (other host)
        stage(f"page settled={ok_settled} at {page.url}")
        now = urlparse(page.url)
        if now.netloc and now.netloc != parts.netloc:      # redirected to another host: its images
            referer = f"{now.scheme}://{now.netloc}/"      # want that host as Referer

        raw_title = (page.evaluate(cfg["title_js"]) if cfg.get("title_js") else None) \
            or page.title()
        title = build_title(clean_title(raw_title, cfg.get("title_strip", [])), cfg, url)

        # key -> (num, y, ext, bytes, sub). Harvest after every tick so virtualized
        # pages that get unloaded again are still captured.
        pages: dict[str, tuple[int | None, float, str, bytes, int]] = {}
        group = cfg.get("group")

        def fetch_item(item: dict) -> tuple[bytes | None, str]:
            data, ext = None, item["ext"]
            if item["b64"]:
                data = base64.b64decode(item["b64"])
            elif item["src"]:  # in-page read blocked (CORS): download with the referer
                try:
                    r = ctx.request.get(item["src"], headers={"Referer": referer}, timeout=20_000)
                    if r.ok:
                        data = r.body()
                        ct = r.headers.get("content-type", "")
                        if ct.startswith("image/"):
                            ext = ct.split("/")[1].split(";")[0].replace("jpeg", "jpg")
                except Exception:
                    pass
            return data, ext

        def harvest() -> bool:
            new = False
            for item in page.evaluate(JS_COLLECT, [min_side, selector, list(pages), group, cfg.get("num_parent")]):
                data, ext = fetch_item(item)
                if data:
                    num = int(item["num"]) if item["num"] and item["num"].isdigit() else None
                    pages[item["key"]] = (num, item["y"], ext, data, item.get("sub", 0))
                    new = True
            return new

        def close_popups() -> None:
            if dismiss:
                try:
                    page.evaluate(JS_DISMISS, dismiss)
                except Exception:
                    pass

        expected, trusted, steps, state = None, False, 0, None

        if paged:
            # one page per URL: visit 1..N and read the main image each time
            expected, trusted = page.evaluate(paged["count_js"]), True
            if not expected:
                raise RuntimeError("Couldn't read the page count for this chapter.")
            pat, tmpl = paged["page_url"]
            sel_tmpl = paged.get("selector_tmpl")
            for n in range(1, expected + 1):
                target, hits = re.subn(pat, tmpl.format(n=n), url)
                if not hits:                    # URL doesn't look like a page URL
                    if n > 1:
                        raise RuntimeError(f"Couldn't build the URL of page {n} from {url}")
                    target = url
                if target != page.url:          # also fixes a start URL that isn't page 1
                    page.goto(target, wait_until="domcontentloaded", timeout=60_000)
                sel = sel_tmpl.format(n=n) if sel_tmpl else selector
                try:
                    page.wait_for_function(JS_MAIN_LOADED, arg=sel, timeout=20_000)
                except Exception:
                    print(f"page {n}: image didn't load in time", file=sys.stderr)
                close_popups()
                got = None
                for item in page.evaluate(JS_COLLECT, [0, sel, [], None]):
                    data, ext = fetch_item(item)
                    if data:
                        got = (n, float(n), ext, data, 0)
                        break
                if got:
                    pages[f"n{n}"] = got
                steps = n
                if debug and (n <= 3 or n % 10 == 0 or n == expected):
                    print(f"page {n}/{expected} collected={len(pages)}", file=sys.stderr)
        else:
            expected_js = cfg.get("expected_js")
            expected = (page.evaluate(expected_js) if expected_js else None) \
                or page.evaluate(JS_EXPECTED)
            trusted = bool(expected)   # reported by the site itself, safe to stop on
            if not expected:           # DOM count; may grow as lazy pages appear, so not trusted
                expected = (page.evaluate("s => s ? document.querySelectorAll(s).length : 0",
                                          selector) or None)
            stage(f"expected={expected} trusted={trusted} selector={selector!r}")
            close_popups()
            harvest()  # whatever is rendered before we move
            stage(f"first harvest: {len(pages)} page(s)")
            stale = 0
            start = time.time()
            while time.time() - start < MAX_SECONDS:
                # wait longer for late loaders while we know pages are still missing
                limit = SETTLE_PASSES * 2 if trusted and len(pages) < expected else SETTLE_PASSES
                if stale >= limit:
                    break
                if eager and expected and len(pages) >= expected:
                    break          # every page <img> was in the DOM and is now collected
                close_popups()
                if cfg.get("next_key"):                    # key-flipped reader (toonkotsu)
                    pos = page.evaluate(cfg["page_pos_js"]) if cfg.get("page_pos_js") else None
                    last = bool(pos and pos[0] >= pos[1])
                    if not last:                           # never flip past the last page: that
                        page.keyboard.press(cfg["next_key"])   # would open the next chapter
                    state = {"atBottom": last, "top": pos[0] if pos else steps, "height": pos[1] if pos else 0}
                    wait_js = JS_VIEWPORT_LOADED
                    time.sleep(0.3)
                else:
                    state = page.evaluate(JS_SWIPER_NEXT)  # paged reader: flip a slide
                if state is None:                          # strip reader: scroll instead
                    state = page.evaluate(JS_SCROLL, [SCROLL_FRACTION, cfg.get("scroll_px", 0)])
                    wait_js = JS_VIEWPORT_LOADED
                else:
                    wait_js = JS_ACTIVE_LOADED
                try:
                    page.wait_for_function(wait_js, timeout=4000)
                except Exception:
                    pass
                time.sleep(SCROLL_PAUSE)

                found_new = harvest()
                steps += 1
                if not trusted and expected_js:    # the page may only show its total later
                    v = page.evaluate(expected_js)
                    if v:
                        expected, trusted = v, True
                if trusted and len(pages) >= expected:
                    break
                if debug and steps == 1 and state.get("el"):
                    print(f"[scroller] {state['el']}  clientHeight={state['client']}  step={state['step']:.0f}px",
                          file=sys.stderr, flush=True)
                if debug and (found_new or state["atBottom"] or steps <= 3 or steps % 10 == 0):
                    print(f"step {steps}: {state['top']:.0f}/{state['height']} pages={len(pages)}"
                          + (f"/{expected}" if expected else ""), file=sys.stderr)
                if state["atBottom"] and not found_new:
                    stale += 1          # at the bottom: give late loaders a few more chances
                    time.sleep(0.6)
                else:
                    stale = 0

            if not pages and selector:  # configured selector matched nothing: try generic
                print(f"selector {selector!r} matched no pages, retrying generically",
                      file=sys.stderr)
                selector, min_side = None, MIN_SIDE
                harvest()

        fb = cfg.get("cdn_fallback")
        if fb and expected and len(pages) < expected:
            # some images failed in the browser (the site swaps in a default cover): fetch them directly,
            # trying the original URL and then the same path on each alternative CDN host
            todo = page.evaluate("""(sel) => [...document.querySelectorAll(sel)].map((el, i) => {
                const m = (el.alt || '').match(/(\\d+)\\s*$/);
                return {num: m ? m[1] : String(i), idx: i, url: new URL(el.dataset.src || el.src, location.href).href};
            })""", fb["list_selector"])
            for it in todo:
                key = "n" + it["num"]
                if key in pages:
                    continue
                u = urlparse(it["url"])
                cands = [it["url"]] + [it["url"].replace(u.netloc, h) for h in fb.get("hosts", []) if h != u.netloc]
                got = None
                for attempt in range(2):
                    for cand in cands:
                        try:
                            r = ctx.request.get(cand, headers={"Referer": page.url})
                            ct = r.headers.get("content-type", "")
                            body = r.body() if r.ok else b""
                            if len(body) > 5000 and ct.startswith("image/"):
                                got = (ct.split("/")[1].split(";")[0].replace("jpeg", "jpg"), body)
                                break
                        except Exception:
                            pass
                    if got:
                        break
                    time.sleep(1.0)
                if got:
                    pages[key] = (int(it["num"]) if it["num"].isdigit() else None, float(it["idx"]), got[0], got[1], 0)
                if debug:
                    print(f"cdn fallback page {it['num']}: {'ok' if got else 'FAILED'}", file=sys.stderr)

        if (trusted and expected and len(pages) != expected) or \
                (not trusted and expected and len(pages) < expected):
            print(f"WARNING: expected {expected} pages but got {len(pages)}", file=sys.stderr)

        if debug:
            DEBUG_DIR.mkdir(exist_ok=True)
            page.screenshot(path=str(DEBUG_DIR / f"debug_{tag}.png"), full_page=False)
            (DEBUG_DIR / f"debug_{tag}.html").write_text(page.content(), encoding="utf-8")
            try:
                rep = page.evaluate(JS_DESCRIBE)
            except Exception as e:
                rep = {"images": [f"describe failed: {e}"], "canvases": [], "overlays": []}
            lines = [
                f"url: {url}",
                f"page title: {page.title()}",
                f"file title: {title}",
                f"selector: {selector}  group: {group}  dismiss: {bool(dismiss)}  "
                f"paged: {bool(paged)}  eager: {eager}",
                f"collected: {len(pages)}  expected: {expected} (trusted={trusted})  steps: {steps}",
                f"last scroll state: {state}",
                "", f"== images ({len(rep['images'])}) ==", *rep["images"],
                "", f"== canvases ({len(rep['canvases'])}) ==", *rep["canvases"],
                "", f"== visible overlays/popups ({len(rep['overlays'])}) ==", *rep["overlays"],
            ]
            (DEBUG_DIR / f"debug_{tag}.txt").write_text("\n".join(lines), encoding="utf-8")
            print(f"debug files: {DEBUG_DIR}/debug_{tag}.txt / .png / .html", file=sys.stderr)
        if lease:
            try:
                page.close()              # our tab only: other downloads may be using this Chrome
            except Exception:
                pass
            lease.release(browser)        # the last one out closes the Chrome
            holder.pop("lease", None)
            try:
                browser.close()           # just disconnects
            except Exception:
                pass
        else:
            browser.close()

    items = list(pages.values())
    if len(items) > 1:      # identical pictures under two page numbers usually mean a wrongly matched page
        import hashlib
        seen: dict[str, int | None] = {}
        for i in sorted(items, key=lambda i: (i[0] is None, i[0] or 0)):
            h = hashlib.sha1(i[3]).hexdigest()
            if h in seen and len(i[3]) > 20_000:
                print(f"WARNING: page {i[0]} is identical to page {seen[h]} (possible mix-up)", file=sys.stderr)
            seen.setdefault(h, i[0])
    if items and all(i[0] is not None for i in items):
        items.sort(key=lambda i: i[0])              # sort by page number
    else:
        items.sort(key=lambda i: (i[1], i[4]))      # vertical position, then spread order
    ordered = [(ext, data) for _, _, ext, data, _ in items]

    if not ordered:
        print("DOM extraction found nothing, using network fallback", file=sys.stderr)
        ordered = list(net_images.values())
    if not ordered:
        raise RuntimeError(
            f"No pages found. Re-run with --debug and send debug/debug_{tag}.txt / .png / .html "
            "(Cloudflare challenge? different reader layout?)."
        )

    cbz_path = out_dir / f"{file_stem(title)}.cbz"
    width = max(3, len(str(len(ordered))))
    with zipfile.ZipFile(cbz_path, "w", zipfile.ZIP_STORED) as zf:
        for i, (ext, data) in enumerate(ordered, 1):
            zf.writestr(f"{i:0{width}d}.{ext}", data)

    print(f"{len(ordered)} pages -> {cbz_path}")
    return cbz_path


def main() -> None:
    ap = argparse.ArgumentParser(description="Manga chapter -> .cbz")
    ap.add_argument("urls", nargs="*", help="chapter URL(s) (prompted if none given)")
    ap.add_argument("-l", "--list", help="text file with one URL per line ('#' = comment)")
    ap.add_argument("-o", "--out", default=".", help="output directory")
    ap.add_argument("--headed", action="store_true",
                    help="show the browser window")
    ap.add_argument("--profile", metavar="DIR", help=argparse.SUPPRESS)   # old flag: accepted, ignored
    ap.add_argument("--debug", action="store_true",
                    help="print progress; write debug/debug_<domain>.txt/.png/.html per site")
    ap.add_argument("--series-info", metavar="FILE",
                    help="series info JSON from manga_metadata.py --json: a ComicInfo.xml built from it "
                         "(series, summary, genres) is added to every .cbz")
    ap.add_argument("--clone-from", metavar="CBZ",
                    help="an existing chapter .cbz of the series: its ComicInfo.xml is copied into every "
                         "downloaded .cbz, changing only <Number> (or <Volume>) and the 'source: <site>' "
                         "line of the summary. Used instead of --series-info")
    ap.add_argument("--number", metavar="N",
                    help="chapter number for ComicInfo.xml (default: read from the file name)")
    ap.add_argument("--sites", action="store_true", help="list supported sites and exit")
    ap.add_argument("--write-sites", nargs="?", const="supported_sites.json", metavar="FILE",
                    help="write the supported-site list as JSON (default supported_sites.json) and exit")
    args = ap.parse_args()

    if args.sites:
        print(f"{'SCORE':>6} {'DOWNLOAD':<11} {'SEARCH':<11} {'METADATA':<11} {'MODE':<8} {'SITE':<28} NOTES")
        for row in supported_sites():
            st = row["status"]
            score = f"{row['score']:.2f}" if row["score"] else "-"
            print(f"{score:>6} {st['download']:<11} {st['search']:<11} {st['metadata']:<11} {row['mode']:<8} "
                  f"{row['domain']:<28} {row['notes']}")
        return
    if args.write_sites:
        print(f"wrote {write_sites_file(args.write_sites)}")
        return

    info = {}
    if args.series_info:
        try:
            info = load_series_info(args.series_info)
        except Exception as e:
            print(f"--series-info: could not read {args.series_info}: {e}", file=sys.stderr)

    urls = list(args.urls)
    if args.list:
        for line in Path(args.list).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                urls.append(line)
    if not urls:
        urls = [input("Chapter link: ").strip()]

    failed = []
    for n, url in enumerate(urls, 1):
        if len(urls) > 1:
            print(f"\n[{n}/{len(urls)}] {url}", file=sys.stderr)
        try:
            cbz = download_chapter(url, args.out, headed=args.headed, debug=args.debug)
            strip = False
            try:
                strip, med, n_pages = cbz_page_shape(cbz)
                if site_config(url).get("long_strip"):     # site is always a vertical strip
                    strip = True
                if n_pages:     # mangacli.sh reads this line
                    print(f"format: {'long-strip' if strip else 'paged'} "
                          f"(median height/width {med:.1f} over {n_pages} pages)")
            except Exception as e:
                print(f"format check failed: {e}", file=sys.stderr)
            if args.clone_from:
                try:
                    if clone_comicinfo(cbz, args.clone_from, args.number if len(urls) == 1 else None,
                                       _host(url)):
                        print(f"ComicInfo.xml cloned into {Path(cbz).name} (source: {_host(url)})")
                except Exception as e:
                    print(f"ComicInfo.xml not cloned: {e}", file=sys.stderr)
            elif info:
                try:
                    if add_comicinfo(cbz, info, args.number if len(urls) == 1 else None, strip,
                                     _host(url)):
                        print(f"ComicInfo.xml added to {Path(cbz).name} (source: {_host(url)})")
                except Exception as e:      # the chapter itself is fine; only the info is missing
                    print(f"ComicInfo.xml not added: {e}", file=sys.stderr)
        except Exception:
            traceback.print_exc()
            failed.append(url)
            if len(urls) == 1:
                sys.exit(1)
    if failed:
        print("\nFailed:\n  " + "\n  ".join(failed), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
