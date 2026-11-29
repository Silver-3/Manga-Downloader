#!/usr/bin/env python3
r"""
manga_metadata.py - look up a series' info (name, genres, description, ...) on the sites
manga_dl.py supports and print it

QUICK START (same setup as manga_dl.py / manga_search.py; keep the three files in one folder)
    python manga_metadata.py "Colorist" --sites mangadex,mangafire

USAGE
    python manga_metadata.py NAME [--sites a,b] [--url SERIES_URL] [--stop-after N]
                             [--json FILE] [--comicinfo [FILE]] [--debug]

OUTPUT (one block per site that had the series)
    name: Colorist
    genres: Monsters, Action, Long Strip, Martial Arts, ...
    description: A world that's stained black. ...
    author: ... / artist: ... / status: ... / year: ...      (only when the site shows them)
    source: mangadex.org  https://mangadex.org/title/...
    Sites with no match / errors are reported on stderr.

OPTIONS
    --sites a,b         only these sites (substring match, commas and spaces both work:
                        --sites mangadex, mangafire). Default: every site, MangaDex first, and
                        the search stops at the first site that has usable info.
    --url URL           read a series page you already have (needs no search). With --sites it is
                        tried after those sites; alone it is the only source.
    --stop-after N      stop once N sites gave usable info (name + genres or description).
                        Default 1 without --sites, 0 (= all the named sites) with --sites.
    --json FILE         write every block plus a "merged" entry (first non-empty value of each
                        field, in site order). manga_dl.py --series-info FILE reads this file.
    --comicinfo [FILE]  also write the merged info as a ComicInfo.xml (default ./ComicInfo.xml)
    --min-score X       how close a result title must be to the name, 0-1 (default 0.75; stricter
                        than manga_search.py because a wrong series would put wrong info in your files)
    --headed / --profile DIR / --chrome / --cdp URL / --launch / --no-launch / --browser-path
                        same as manga_search.py
    --debug             write debug/debug_meta_<domain>.txt (+ .png/.html of the series page)

WHICH SEARCH RESULT
    The best-scoring result is read. When several results score the same (a duplicate listing next to the real
    page), up to 3 are read and the one with the most info (description, genres, author, year, ...) is used;
    with --debug the debug file lists each one ("tied result ... richness N").

SITES
    mangadex.org    official API: tags (all of them: genre, theme, format), description, authors
    everything else the series page is read with generic logic: JSON-LD / og: tags, "Genres:" style
                    labels, genre links. Every site starts as status "guess" until you have run it.

TUNING A SITE (same loop as manga_search.py)
    1. python manga_metadata.py "series you know is there" --sites SITE --debug
    2. Open debug/debug_meta_SITE.txt: it shows what each field was read from. A wrong or empty field
       means the generic guess missed; put a CSS selector in META["SITE"] (below) and re-run.
    3. When the output is right, set that site's "status" to "working" (shown as status.metadata in
       supported_sites.json; regenerate it with  python manga_dl.py --write-sites).

SITE CONFIG KEYS (META dict below; all optional)
    status               "working" / "configured" / "guess" / "blocked"
    handler              "mangadex" = official API, no browser
    title_selector       CSS selector of the series title
    description_selector CSS selector of the synopsis (innerText is used, so paragraphs stay)
    genre_selector       CSS selector of the genre/tag <a> elements (one per genre)
    author_selector / artist_selector / status_selector / year_selector / type_selector
    type_label           regex (case-insensitive) of the label that names the type when the site calls it something other than
                         "Type" (kagane.moe: r"^format$"); the value next to that label is the type
    description_exact    True = description_selector is the whole synopsis: never "complete" it from a bigger element when
                         it ends in "..." / "…" (a real trailing "…" made the reader grab the comments too)
    expand               list of CSS selectors to click first ("Read more" buttons)
    series_wait          CSS selector to wait for on the series page (JS-rendered sites)
    no_expand            True = never click "more" buttons (they navigate away on some sites)
    year_regex           regex run on the page's HTML when no year was found (group 1 = the year), for sites
                         that only keep it in embedded app data
    type_url_regex       regex run on the series URL when the page shows no type (group 1 = the type, e.g.
                         r"-(manhwa|manhua|webtoon)/?$"); manhwa / manhua / webtoon add "Long Strip"
    genre_class_prefix   add the genres found as CSS classes with this prefix on the first element that has them
                         (WordPress posts: "wp-manga-genre-"; "wp-manga-genre-martial-arts" -> "Martial Arts"). Joined to genre_selector's.
    description_strip    list of regexes removed (once, first match) from the synopsis: site boilerplate around it
    type_from_description  regex run on the raw synopsis when no type was found (group 1 = the type; "(Source: WEBTOON)")
    long_strip           True = every series on the site is read as a vertical strip: "Long Strip" is always added (for sites
                         whose reader stacks pages into one scrolling column but cuts them into ~1000x1414 slices, so the
                         page_ratio shape test would say "paged"; same reason as "long_strip" in manga_dl.py)
    page_ratio           True = when nothing says Long Strip, open chapter 1 and measure its page shapes with
                         manga_dl's image_size / LONG_STRIP_RATIO (median height/width >= 3 adds "Long Strip")
    no_artist            True = the site has no artist field; drop whatever the generic reader guessed
    no_author / no_year  same for the author / year (e.g. a "Release" year that is the upload year)
    page_json            name of a window.<name> object holding the series data (read instead of the
                         HTML; fields: title, synopsis, genres[{name}], authors[{name,type}], status,
                         type, released)

USING IT FROM OTHER SCRIPTS
    from manga_metadata import fetch_all, merge
    metas = fetch_all("Colorist", sites=["mangadex.org"])          # list of Meta
    info = merge(metas)                                            # dict, ready for manga_dl.comicinfo_xml
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import traceback
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import quote, urlparse

from manga_dl import DEBUG_DIR, MD_API, _api_json, site_tag, supported_sites

# manga_search (and with it playwright) is only needed for sites that use a browser; it is
# imported lazily so `--sites mangadex` works with nothing but the standard library.

# ---- tunables ---------------------------------------------------------------
MIN_SCORE = 0.75        # the matched title must score at least this against the name
MAX_GENRES = 25
# search results whose title score is within TIE_MARGIN of the best count as the same title; up to MAX_TIED of
# them are read and the one with the most info wins
TIE_MARGIN = 0.005
MAX_TIED = 3
# A "Type" shown on the series page (Type: Manhwa) that means vertical-scroll reading: "Long Strip"
# is added to the genres, which makes manga_dl.py write the webtoon reading direction.
LONG_STRIP_TYPES = {"manhwa", "manhua", "webtoon"}
# A genre/tag with one of these names means the same ("Webtoons" on fanfox.net): "Long Strip" is added
LONG_STRIP_GENRES = {"webtoon", "webtoons", "manhwa", "manhua"}
# sites that print a placeholder instead of a credit (mgeko.cc: "Updating"): not a name
PLACEHOLDER_NAMES = {"updating", "unknown", "n/a", "na", "none", "-", "?"}
MD_RATINGS = ("safe", "suggestive", "erotica", "pornographic")   # MangaDex hides the last two by default

# ---- per-site metadata configs (add / fix sites here) -----------------------
# Madara (WordPress) theme: the same markup on every Madara site
_MADARA = {
    "title_selector": ".post-title h1",
    "description_selector": ".description-summary .summary__content",
    "genre_selector": ".genres-content a",
    "author_selector": ".author-content a",
    "artist_selector": ".artist-content a",
}

# manganato.gg / nelomanga.net / vegetamanga.com: one engine. Info block is <ul class="manga-info-text">:
# "Author(s) : RAIN", "Status : Ongoing", a genres <li>. og:description is site boilerplate; the real synopsis
# is #contentBox ("<TITLE> summary: ... (Source: WEBTOON)"). No Type field: "(Source: WEBTOON)" in the synopsis
# gives webtoon, otherwise the page shapes of chapter 1 decide. If #contentBox is missing the generic reader runs.
_NATO = {
    "title_selector": ".manga-info-text h1",
    "description_selector": "#contentBox", "description_exact": True,
    "description_strip": [r"^.*?\bsummary\s*:\s*", r"\s*\(Source:[^)]*\)\s*$"],
    "type_from_description": r"\(Source:\s*(webtoons?)\s*\)",
    "genre_selector": "li.genres a",
    "no_artist": True,
    "page_ratio": True,
}

META: dict[str, dict] = {
    # official API
    "mangadex.org": {"handler": "mangadex", "status": "working"},
    # Madara-like, but: the title is h1.post-title, genres are the .tags links under it. NOT the
    # wp-manga-genre-* classes of the post wrapper: they are the same on every series (action, adventure, drama,
    # fantasy, manhwa, seinen), so they added Drama / Manhwa / Seinen to a manhua. The "Release" year is in .summary-content-release and the
    # page has no author (the generic reader took the site name "ZazaManga"). The synopsis is wrapped in
    # generated "About X" / "Highlights of X" paragraphs (stripped in clean_description) and ends with a "---"
    # link list (also stripped). The search lists a duplicate / broken copy of some series ("eleceedd", 3
    # genres, year 2026) next to the real page ("eleceed", 2018): browser_site prefers the result whose URL
    # slug is the title (…/eleceed), else the richer page.
    "zazamanga.com": {
        **_MADARA, "status": "working", "no_expand": True,
        "title_selector": "h1.post-title",
        "genre_selector": ".post-content .tags a[href*='manga-genre']",
        "year_selector": ".summary-content-release a",
        "no_author": True,
    },
    # JSON-LD / og:description are cut off ("No,..."), the full text is in
    # #description-text (it is only visually clamped until "Show more" is clicked)
    "asurascans.com": {"status": "working", "description_selector": "#description-text"},
    # SPA: the whole series is embedded as `window.mangaPage = {"mangaPage": {...}}`. Its "Show more"
    # style buttons are router links that open /recommendations, so nothing is clicked here.
    # the series page only shows a "Read full synopsis +" link; the text itself is in a modal
    # (the site's own synopsis is cut short with "...", that is all it has)
    "bato1.co.uk": {"status": "working", "description_selector": "#synopsisModal p.text-muted"},
    # the type (MANHWA) is the small label above the title, next to the status: <span class="text-accent-text">
    "coffeemanga.net": {"status": "working", "type_selector": "p > span.text-accent-text"},
    # details are in a collapsed panel (still in the DOM); the genres are the first block there, the
    # others are tags / formats / trackers. Credits are Story + Art links, told apart by their href.
    "comix.to": {
        "status": "working", "no_expand": True, "series_wait": ".mpage__title",
        "title_selector": ".mpage__title",
        "description_selector": ".mpage__desc",
        "genre_selector": ".mpage__detail:first-child .mpage__chip",
        "author_selector": ".mpage__credit-name[href*='authors=']",
        "artist_selector": ".mpage__credit-name[href*='artists=']",
        "status_selector": ".mpage__badge--status",
        "year_selector": ".mpage__badge.mono:not(.mpage__badge--lang)",
        "type_selector": ".mpage__badge--type",
    },
    # old-style site: the visible synopsis is cut off with "...more" (its link copies .fullcontent over it
    # when clicked); the hidden .fullcontent has the whole text, so it is read directly and nothing is
    # clicked. The genre list includes "Webtoons" (the site's own tag), which also means Long Strip.
    "fanfox.net": {
        "status": "working", "no_expand": True,
        "title_selector": ".detail-info-right-title-font",
        "description_selector": ".fullcontent",
        "genre_selector": ".detail-info-right-tag-list a",
        "author_selector": ".detail-info-right-say a",
        "status_selector": ".detail-info-right-title-tip",
    },
    # same engine as fanfox.net (identical class names): the visible synopsis is cut off with "...",
    # the hidden .fullcontent has the whole text. The "Webtoons" genre also adds Long Strip.
    "mangahere.cc": {
        "status": "working", "no_expand": True,
        "title_selector": ".detail-info-right-title-font",
        "description_selector": ".fullcontent",
        "genre_selector": ".detail-info-right-tag-list a",
        "author_selector": ".detail-info-right-say a",
        "status_selector": ".detail-info-right-title-tip",
    },
    # no selectors needed: title, genres (JSON-LD, incl. the "Webtoon" tag that adds Long Strip), authors
    # and description are all read from the page's JSON-LD / meta tags
    "mangaball.com": {"status": "working"},
    # the generic reader picked the genres of a recommended title (Drama, Romance) and found no author.
    # The page has no type / format field, so Long Strip cannot be told from it (MangaDex usually has it).
    # Year is in "FIRST BLOOMED · 2025", the first eyebrow line directly inside the page shell.
    "mangacherri.com": {
        "status": "working", "no_expand": True,
        "title_selector": ".cherri-detail__copy h1",
        "description_selector": ".cherri-detail__description",
        "genre_selector": ".cherri-detail__chips a",
        "author_selector": ".cherri-detail__copy > p:not([class]) > strong",
        "status_selector": ".cherri-detail__copy > .eyebrow",
        "year_selector": ".cherri-shell > p.eyebrow",
    },
    # type = the first badge of the title block (Manhwa); the year is not shown anywhere on the page, it is
    # only in the embedded app data (...\"year\",2025...). "Long Strip" follows from the Manhwa type.
    "mangadot.net": {
        "status": "working", "no_expand": True,
        "type_selector": "main header > div:first-child > span:first-child",
        "year_regex": r'\\"year\\",\s*((?:19|20)\d{2})\b',
    },
    # the generic reader took the site-wide boilerplate as description and "all" as type. The year is the
    # plain badge after the status badge (no class of its own), so it is matched by its HTML.
    "mangafire.to": {
        "status": "working", "no_expand": True,
        "title_selector": ".title-detail__title",
        "description_selector": ".title-detail__synopsis p",
        "genre_selector": ".title-detail__tags a",
        "author_selector": ".title-detail__credit-link[href*='authors=']",
        "artist_selector": ".title-detail__credit-link[href*='artists=']",
        "status_selector": ".badge--status",
        "type_selector": ".title-detail__badges .badge:first-child",
        "year_regex": r'<span class="badge">((?:19|20)\d{2})</span>',
    },
    # the generic reader took the "Top tags" sidebar (user tags with vote counts) as genres. The real
    # genres are the links in the info table; the "N released" year there is not reliable, so no year.
    "mangago.me": {
        "status": "working", "no_expand": True,
        "description_selector": ".manga_summary",
        "genre_selector": ".manga_right a[href*='/genre/']",
    },
    # the info table has one "Author(s) / Artist(s):" row (<a class="author"> links, not told apart), so they
    # are all read as authors. Scoped to .authors: the "More from author / artist" sidebar has author links too.
    "mangakatana.com": {
        "status": "working", "no_expand": True,
        "author_selector": ".d-cell-small.value.authors a.author",
    },
    # Vue SPA with CSS-module class names (TitleDetailHeader-module_overview_32fOi): the hash suffix changes
    # with every site build, so the stable prefix is matched. The generic reader took the site-wide meta
    # description. The page only has title, author (story + art, one name), summary and an age rating:
    # no genres, no year, no status field (just an update schedule), so those stay empty.
    "mangaplus.shueisha.co.jp": {
        "status": "working", "no_expand": True,
        "series_wait": "[class*='TitleDetailHeader-module_overview_']",
        "title_selector": "h1[class*='TitleDetailHeader-module_title_']",
        "description_selector": "[class*='TitleDetailHeader-module_overview_']",
        "author_selector": "[class*='TitleDetailHeader-module_author_']",
    },
    # the generic reader took the <title> tag ("[Manga]: Manga Colorist Read"), the site's boilerplate meta
    # description and, for Colorist, "LEGEND" as artist. The synopsis starts with a generated sentence
    # ("X is a Manga/Manhwa/Manhua in english language ... The Summary is", stripped in clean_description).
    # Genres are the "Categories" list (the long "Tags" list is not used). Authors are often the
    # placeholder "Updating" (dropped). Most titles are manhwa but the page only says so for some (a
    # "Manhwa" category or "Webtoon" tag), so the type is also taken from a "-manhwa" URL slug.
    "mgeko.cc": {
        "status": "working", "no_expand": True,
        "title_selector": "h1.novel-title",
        "description_selector": "#info p.description", "description_exact": True,
        "genre_selector": ".categories a.property-item",
        "author_selector": ".novel-info .author [itemprop='author']",
        "status_selector": ".header-stats > span:last-child > strong",
        "type_url_regex": r"-(manhwa|manhua|webtoon)/?$",
        "no_artist": True,
    },
    # the generic reader found name, genres (the site's "genres" row is its whole tag list), description and
    # authors, but no status / year / type: they are the links of the "properties" line under the title
    # (Manhwa / completed / 2018 / shounen). Authors and artists share one "Authors" row (not told apart).
    "toonkotsu.com": {
        "status": "working", "no_expand": True,
        "status_selector": "div.properties a[href*='status=']",
        "year_selector": "div.properties a[href^='/year/']",
        "type_selector": "div.properties a[href*='lang=']",
    },
    # MangaReader (WordPress) theme. Series page shows Type / Status / Released / Author as .imptdt blocks
    # (label + <i>value</i>) in that order, genres as /genres/<x>/ links. Confirmed by a real run (title, genres, description, author, status, year, type).
    "en-thunderscans.com": {
        "status": "working", "no_expand": True,
        "title_selector": "h1.entry-title",
        "description_selector": ".entry-content[itemprop='description'], .entry-content",
        "genre_selector": ".mgen a",
        "type_selector": ".tsinfo .imptdt:nth-child(1) i",
        "status_selector": ".tsinfo .imptdt:nth-child(2) i",
        "year_selector": ".tsinfo .imptdt:nth-child(3) i",
        "author_selector": ".tsinfo .imptdt:nth-child(4) i",
    },
    # mobile copy of fanfox.net, never looked up (see also manga_search.py)
    "m.fanfox.net": {"status": "guess", "mirror_of": "fanfox.net"},
    "atsu.moe": {"status": "working", "no_expand": True, "page_json": "mangaPage"},
    # series page = /list?title_no=N. Genre is one <h2 class="genre">, the title an <h1 class="subj">
    # with a <br> in it (innerText keeps the space). Everything on Webtoons is a vertical strip, so
    # the URL regex makes the type "webtoon" (-> Long Strip). Name, description and author confirmed
    # from a debug file; genre selector not re-run.
    "webtoons.com": {
        "status": "working", "no_expand": True,
        "title_selector": "h1.subj",
        "genre_selector": "h2.genre",
        "type_url_regex": r"(webtoon)s\.com",
    },
    # ---- new sites (GUESS)
    # manganato.gg / nelomanga.net / vegetamanga.com share one engine (see _NATO above). manganato.gg is confirmed.
    "manganato.gg": {"status": "working", **_NATO},
    "nelomanga.net": {"status": "working", **_NATO},
    "vegetamanga.com": {"status": "working", **_NATO},
    # kagane.moe: configured from a debug file. JSON-LD (ComicSeries) gives title, genres and the synopsis; the
    # "Details" grid has Status and a "Format" row (Manhwa ...) that the generic reader doesn't know as a type.
    # The synopsis is markdown: "**Original Webtoon:** [Kakaopage](...) **Official Translations:** ..." and a
    # "[This series was migrated from the old Kagane ...]" note follow the real text, so both are cut off.
    # No author/artist on the page for most copies (a few carry them in the JSON-LD: used when present).
    "kagane.moe": {"status": "working",
                   "type_label": r"^format$",
                   "description_strip": [r"\s*\*\*[^*\n]{2,40}:\*\*.*$",
                                        r"\s*\[This series was migrated from the old Kagane[^\]]*\]\s*$"]},
    "mangapill.com": {"status": "working"},
    # Series page (/en/<slug>?content_id=N) read by a real run: name, genres (the .detail-tags-info links),
    # description and author were all found by the generic reader. The page has no type field, and chapter 1's
    # pages are cut into ~1000x1414 slices (page_ratio 1.41 = "paged"), but the reader is one vertical scroll
    # column for every series, so Long Strip is forced. Status ("completed") is in .detail-status.
    "mangatoon.mobi": {"status": "working", "no_expand": True, "long_strip": True,
                       "title_selector": "h1.detail-title",
                       "genre_selector": ".detail-tags-info a",
                       "status_selector": ".detail-status"},
    "drakecomic.net": {"status": "working"},
}
DEFAULT_META: dict = {"status": "guess"}


def meta_cfg(domain: str) -> dict:
    return META.get(domain, DEFAULT_META)


def site_meta_status(domain: str) -> str:
    """The status.metadata value in supported_sites.json."""
    return meta_cfg(domain).get("status", "guess")


# ---- data -------------------------------------------------------------------
@dataclass
class Meta:
    site: str = ""
    name: str = ""
    genres: list[str] = field(default_factory=list)
    description: str = ""
    authors: list[str] = field(default_factory=list)
    artists: list[str] = field(default_factory=list)
    status: str = ""
    year: str = ""
    type: str = ""
    url: str = ""
    score: float = 0.0
    error: str = ""
    seconds: float = 0.0

    def usable(self) -> bool:
        return bool(self.name and (self.genres or self.description) and not self.error)

    def richness(self) -> int:
        """How much the page told us (used to pick between search results that score the same)."""
        return (3 * bool(len(self.description) >= 40) + len(self.genres) + 2 * bool(self.authors)
                + bool(self.artists) + bool(self.year) + bool(self.status) + bool(self.type))


class MDbg:
    """Debug notes for one site; written to debug/debug_meta_<tag>.txt when --debug is on."""

    def __init__(self, on: bool, tag: str):
        self.on, self.tag, self.lines = on, tag, []

    def log(self, *a) -> None:
        self.lines.append(" ".join(str(x) for x in a))

    def snap(self, page) -> None:
        if not self.on:
            return
        try:
            DEBUG_DIR.mkdir(exist_ok=True)
            page.screenshot(path=str(DEBUG_DIR / f"debug_meta_{self.tag}.png"), full_page=False)
            (DEBUG_DIR / f"debug_meta_{self.tag}.html").write_text(page.content(), encoding="utf-8")
        except Exception as e:
            self.log(f"snapshot failed: {e}")

    def save(self) -> None:
        if self.on:
            DEBUG_DIR.mkdir(exist_ok=True)
            (DEBUG_DIR / f"debug_meta_{self.tag}.txt").write_text("\n".join(self.lines), encoding="utf-8")
            print(f"  debug files: {DEBUG_DIR}/debug_meta_{self.tag}.txt (+ .png/.html)", file=sys.stderr)


# ---- text cleanup -----------------------------------------------------------
_SEP_LINE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,}|={3,})\s*$", re.M)


def clean_description(text: str, markdown: bool = False) -> str:
    """Tidy a synopsis: no trailing 'show more' / site boilerplate, paragraphs kept."""
    text = (text or "").replace("\r", "")
    if markdown:                      # MangaDex: after a '---' line come links, other languages, etc.
        text = _SEP_LINE.split(text, maxsplit=1)[0]
        text = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m[1] or m[2], text)
    # mangago.me puts a generated sentence in front of the real synopsis:
    # "X is a Manga/Manhwa/Manhua in (English/Raw) language, ... written by ... This Comic is About"
    text = re.sub(r"^\s*[^\n]{0,200}?\bis a Manga/Manhwa/Manhua in \(English/Raw\) language\b.*?"
                  r"(?:This Comic is About|\n)\s*", "", text, count=1, flags=re.I | re.S)
    # mgeko.cc: "X is a Manga/Manhwa/Manhua in english language, ... fastest updating comic site. The Summary is"
    text = re.sub(r"^\s*[^\n]{0,200}?\bis a Manga/Manhwa/Manhua in english language\b.*?\bThe Summary is\s*", "", text,
                  count=1, flags=re.I | re.S)
    # zazamanga.com: generated "About X / ... / Highlights of X" paragraphs come before the real synopsis
    text = re.sub(r"^\s*About [^\n]{1,100}\n.{0,1500}?\n\s*Highlights of [^\n]{1,100}\n+", "", text,
                  count=1, flags=re.I | re.S)
    # a trailing "---" line followed only by "- ..." bullet lines is a link list (official translations, ...)
    text = re.sub(r"\n\s*-{3,}[ \t]*\n(?:[ \t]*[-•*] [^\n]*(?:\n|$))+\s*$", "", text)
    # an "Associated Names" / "Alternative Names" block on its own line after the synopsis (zazamanga.com)
    text = re.split(r"\n\s*(?:associated|alternative|alternate|other) names?\s*:?\s*\n", text, maxsplit=1, flags=re.I)[0]
    text = re.sub(r"^\s*(?:synopsis|description|summary|plot|overview)\s*[:\-]?\s*\n?", "", text, flags=re.I)
    text = re.sub(r"\s*(?:\.\.\.|…)?\s*(?:read|show|view|see)\s+(?:more|less)\s*$", "", text, flags=re.I)
    text = "\n".join(line.strip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def clean_name(name: str, site: str = "") -> str:
    name = re.sub(r"\s+", " ", name or "").strip()
    name = re.sub(r"^\s*read\s+", "", name, flags=re.I)
    name = re.sub(r"\s*[|\-–—]\s*[^|\-–—]*(?:manga|manhwa|manhua|read|online|scans?|\.\w{2,3})[^|\-–—]*$", "",
                  name, flags=re.I) if re.search(r"\s[|\-–—]\s", name) else name
    name = re.sub(r"\s*\((?:manga|manhwa|manhua|webtoon|official)\)\s*$", "", name, flags=re.I)
    return name.strip()


def clean_list(items, limit: int = 0, max_len: int = 40) -> list[str]:
    seen, out = set(), []
    for x in items or []:
        x = re.sub(r"\s+", " ", str(x or "")).strip(" ,;/|•·")
        if not x or len(x) > max_len or x.lower() in seen or x.lower() in {"genres", "genre", "tags", "tag"}:
            continue
        seen.add(x.lower())
        out.append(x)
    return out[:limit] if limit else out


def split_names(items: list[str]) -> list[str]:
    """['A, B', 'C'] -> ['A', 'B', 'C'] (sites that glue several authors into one element)."""
    out: list[str] = []
    for it in items or []:
        out += [p for p in re.split(r"\s*[,;/&]\s*|\s+and\s+", it) if p.strip()]
    # placeholders some sites print when the author is not known
    return [n for n in clean_list(out) if n.lower() not in {"unknown", "n/a", "none", "-", "updating"}]


# ---- MangaDex (official API) ------------------------------------------------
def _md_url_params() -> str:
    return "includes%5B%5D=author&includes%5B%5D=artist&" + "&".join(
        f"contentRating%5B%5D={r}" for r in MD_RATINGS)


def md_to_meta(m: dict, domain: str = "mangadex.org") -> Meta:
    a = m["attributes"]
    titles = a.get("title") or {}
    name = titles.get("en") or next(
        (v for alt in a.get("altTitles", []) for k, v in alt.items() if k == "en"), "") or next(
        iter(titles.values()), "")
    descs = a.get("description") or {}
    desc = descs.get("en") or next(iter(descs.values()), "")
    tags = [(t["attributes"]["name"].get("en") or next(iter(t["attributes"]["name"].values()), ""))
            for t in a.get("tags", [])]
    rel = lambda kind: [r["attributes"]["name"] for r in m.get("relationships", [])
                        if r.get("type") == kind and r.get("attributes", {}).get("name")]
    return Meta(site=domain, name=name, genres=clean_list(tags, MAX_GENRES),
                description=clean_description(desc, markdown=True),
                authors=clean_list(rel("author")), artists=clean_list(rel("artist")),
                status=(a.get("status") or "").replace("_", " "),
                year=str(a.get("year") or ""), url=f"https://mangadex.org/title/{m['id']}")


def md_search(query: str, min_score: float, dbg: MDbg) -> Meta | None:
    from difflib import SequenceMatcher

    def score(q: str, t: str) -> float:       # same scoring as manga_search.score
        norm = lambda s: re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", s.lower())).strip()
        q, t = norm(q), norm(t)
        if not q or not t:
            return 0.0
        if q == t:
            return 1.0
        if all(w in set(t.split()) for w in q.split()):
            return 0.75 + 0.25 * min(1.0, len(q) / len(t))
        return 0.9 * SequenceMatcher(None, q, t).ratio()

    url = f"{MD_API}/manga?title={quote(query)}&limit=10&order%5Brelevance%5D=desc&{_md_url_params()}"
    dbg.log(f"api: {url}")
    best, best_sc = None, 0.0
    for m in _api_json(url)["data"]:
        a = m["attributes"]
        names = list((a.get("title") or {}).values()) + [v for alt in a.get("altTitles", [])
                                                         for v in alt.values()]
        sc = max((score(query, n) for n in names), default=0.0)
        dbg.log(f"  {sc:.2f} | {(a.get('title') or {}).get('en') or names[:1]} | {m['id']}")
        if sc > best_sc:
            best, best_sc = m, sc
    if best is None or best_sc < min_score:
        return None
    meta = md_to_meta(best)
    meta.score = round(best_sc, 3)
    return meta


def md_by_url(url: str) -> Meta:
    m = re.search(r"/title/([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})", url, re.I)
    if not m:
        raise ValueError("no MangaDex title id in that URL")
    data = _api_json(f"{MD_API}/manga/{m[1]}?{_md_url_params()}")["data"]
    meta = md_to_meta(data)
    meta.score = 1.0
    return meta


# ---- browser sites ----------------------------------------------------------
# Clicks "Read more" style buttons (never real links, which would navigate away).
JS_EXPAND_META = r"""
(sels) => {
  let n = 0;
  const click = (el) => { const r = el.getBoundingClientRect(); if (r.width > 0 && r.height > 0) { el.click(); n++; } };
  for (const s of sels || []) { try { document.querySelectorAll(s).forEach(click); } catch (e) {} }
  const re = /^(read|show|view|see)\s+more$|^more$|^expand$|^\.\.\.\s*more$/i;
  for (const el of document.querySelectorAll('button, [role=button], summary, a, span, div')) {
    const t = (el.textContent || '').trim();
    if (t.length > 20 || !re.test(t) || el.children.length > 1) continue;
    const href = el.getAttribute('href');
    if (href && href !== '#' && !href.startsWith('javascript')) continue;
    click(el);
  }
  return n;
}
"""

# Reads series data embedded as window.<name> (name or name.sub), e.g. atsu.moe's window.mangaPage.
JS_PAGE_JSON = r"""
(name) => {
  let d = window[name];
  if (d && d[name]) d = d[name];
  if (!d || typeof d !== 'object') return null;
  const names = (a) => (a || []).map(x => typeof x === 'string' ? x : (x && x.name) || '').filter(Boolean);
  const people = (t) => names((d.authors || []).filter(x => (x.type || '').toLowerCase() === t));
  let year = '';
  if (typeof d.released === 'number') year = String(new Date(d.released).getUTCFullYear());
  else if (d.released) year = String(d.released);
  const how = {};
  const out = {title: d.title || d.englishTitle || '', description: d.synopsis || d.description || '',
               genres: names(d.genres), authors: people('author'), artists: people('artist'),
               status: d.status || '', year: year, type: d.type || '', how: how};
  for (const k of ['title', 'description', 'genres', 'authors', 'artists', 'status', 'year', 'type'])
    if (out[k] && out[k].length) how[k] = 'window.' + name;
  return out;
}
"""

# Reads the series page. cfg = the site's selectors. "how" says where each field came from.
JS_META = r"""
(cfg) => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const block = (e) => ((e && (e.innerText || e.textContent)) || '')
      .replace(/\r/g, '').replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
  const all = (s) => { try { return s ? [...document.querySelectorAll(s)] : []; } catch (e) { return []; } };
  const meta = (n) => { const e = document.querySelector(`meta[property="${n}"], meta[name="${n}"]`);
                        return e ? clean(e.getAttribute('content')) : ''; };
  const inChrome = (e) => !!e.closest('header, nav, footer');
  const uniq = (a) => [...new Set(a.map(clean).filter(Boolean))];
  const out = {title: '', description: '', genres: [], authors: [], artists: [], status: '', year: '', how: {}};

  // JSON-LD (some sites describe the series there)
  const ld = [];
  for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
    try { const j = JSON.parse(s.textContent);
          (Array.isArray(j) ? j : (j['@graph'] || [j])).forEach(x => x && typeof x === 'object' && ld.push(x));
    } catch (e) {}
  }
  const item = ld.find(x => /Book|Comic|CreativeWork|Series|Manga|Periodical/i.test([].concat(x['@type'] || []).join(' '))) || null;
  const ldNames = (v) => uniq([].concat(v || []).map(x => typeof x === 'string' ? x : (x && x.name) || ''));

  // "Genres: A B C" / <dt>Genres</dt><dd>...</dd>: find a short label, then the values next to it
  const LABEL_TAGS = 'dt, th, td, strong, b, label, h2, h3, h4, h5, h6, span, div, p, li';
  const labelBox = (re) => {
    for (const el of document.querySelectorAll(LABEL_TAGS)) {
      const own = clean(el.textContent);
      if (own.length > 28 || !re.test(own) || inChrome(el)) continue;
      const cands = [el.nextElementSibling, el.parentElement].filter(Boolean);
      const infos = cands.map(c => ({el: c, links: [...c.querySelectorAll('a')].filter(a => !el.contains(a)),
                                     text: clean(c.textContent).replace(own, '').replace(/^[:：\s]+/, '').trim()}))
                         .filter(i => i.text && i.text.length <= 500);
      if (!infos.length) continue;
      const sib = infos[0].el === el.nextElementSibling ? infos[0] : null;
      const pick = (sib && (sib.links.length >= 2 || !infos[1] || !infos[1].links.length)) ? sib : infos[infos.length - 1];
      return pick;
    }
    return null;
  };
  // \"Author(s) : RAIN\" in ONE element (manganato.gg <li>): label and value share the text node
  const inlineText = (labels) => {
    const rx = new RegExp('^(?:' + labels + ')\\s*(?:\\(s\\))?\\s*[:：]\\s*(.+)$', 'i');
    let best = '', bestLen = 1e9;
    for (const el of document.querySelectorAll('li, p, div, span, td')) {
      if (inChrome(el)) continue;
      const tx = clean(el.textContent);
      if (tx.length > 200 || tx.length >= bestLen) continue;
      const m = rx.exec(tx);
      if (m && m[m.length - 1] && m[m.length - 1].trim()) { best = m[m.length - 1].trim(); bestLen = tx.length; }
    }
    return best;
  };
  const labelText = (re) => { const b = labelBox(re); return b ? b.text : ''; };
  const labelLinks = (re) => { const b = labelBox(re); return b ? b.links.map(a => clean(a.textContent)) : []; };

  const groupLinks = (hrefRe) => {            // biggest run of sibling links whose href looks like a genre page
    const groups = [new Map(), new Map()];
    for (const a of document.querySelectorAll('a[href]')) {
      if (inChrome(a) || !hrefRe.test(a.getAttribute('href') || '')) continue;
      const t = clean(a.textContent);
      if (!t || t.length > 30) continue;
      [a.parentElement, a.parentElement && a.parentElement.parentElement].forEach((k, i) => {
        if (!k) return;
        if (!groups[i].has(k)) groups[i].set(k, []);
        groups[i].get(k).push(t);
      });
    }
    let best = [];
    for (const g of groups) for (const v of g.values()) if (v.length > best.length && v.length <= 20) best = v;
    return best;
  };

  // title
  let t = '';
  if (cfg.title_selector) { t = clean(((all(cfg.title_selector)[0] || {}).innerText) || ((all(cfg.title_selector)[0] || {}).textContent)); if (t) out.how.title = 'title_selector'; }
  if (!t && item && item.name) { t = clean(item.name); out.how.title = 'json-ld'; }
  if (!t) { const h = [...document.querySelectorAll('h1')].find(h => !inChrome(h) && clean(h.textContent)); if (h) { t = clean(h.textContent); out.how.title = 'h1'; } }
  if (!t) { t = meta('og:title'); if (t) out.how.title = 'og:title'; }
  out.title = t;

  // description: configured selector, else the longest of json-ld / labelled block, else the meta tags
  let d = '';
  if (cfg.description_selector) { d = block(all(cfg.description_selector)[0]); if (d) out.how.description = 'description_selector'; }
  if (!d) {
    const cands = [];
    if (item && item.description) cands.push(['json-ld', String(item.description)]);
    const hb = [...document.querySelectorAll('h1,h2,h3,h4,h5,h6,strong,b,div,span,p')].find(el =>
      !inChrome(el) && clean(el.textContent).length <= 30 &&
      /^(synopsis|description|summary|plot|story|overview|about( this (series|manga|manhwa|manhua|comic))?)\s*[:：]?$/i.test(clean(el.textContent)));
    if (hb) {
      const sib = hb.nextElementSibling, par = hb.parentElement;
      const s1 = block(sib), s2 = par ? block(par).replace(clean(hb.textContent), '').trim() : '';
      cands.push(['heading', s1.length >= 40 ? s1 : s2]);
    }
    cands.sort((a, b) => b[1].length - a[1].length);
    if (cands.length && cands[0][1].length >= 40) { d = cands[0][1]; out.how.description = cands[0][0]; }
  }
  if (!d) { for (const n of ['og:description', 'description', 'twitter:description']) { d = meta(n); if (d) { out.how.description = n; break; } } }
  // a description cut off with "..." (json-ld / og: tags often are): look for the full text on the page,
  // i.e. the smallest element that starts with the same words and is longer
  if (d && !cfg.description_exact && /(\.\.\.|…)\s*$/.test(d)) {
    const stem = clean(d).replace(/(\.\.\.|…)\s*$/, '').trim();
    const prefix = stem.slice(0, 40);
    let best = '', bestLen = 1e9;
    for (const el of document.querySelectorAll('p, div, section, article, span')) {
      if (inChrome(el)) continue;
      const full = block(el), n = clean(full).length;
      if (n > stem.length + 3 && n < bestLen && clean(full).startsWith(prefix)) { best = full; bestLen = n; }
    }
    if (best) { d = best; out.how.description = (out.how.description || '') + ' + expanded from page'; }
  }
  out.description = d;

  // genres
  let g = all(cfg.genre_selector).map(e => clean(e.textContent));
  if (g.length) out.how.genres = 'genre_selector';
  if (!g.length && item && item.genre) { g = ldNames(item.genre); if (g.length) out.how.genres = 'json-ld'; }
  if (!g.length) { g = labelLinks(/^(genres?|tags?|categories|category)\s*[:：]?$/i); if (g.length) out.how.genres = 'label links'; }
  if (!g.length) { g = groupLinks(/(genres?|tags?|categor(?:y|ies))(?:[\/=_-]|$)/i); if (g.length) out.how.genres = 'genre links'; }
  if (!g.length) { const tx = labelText(/^(genres?|tags?|categories)\s*[:：]?$/i); if (tx) { g = tx.split(/\s*[,/|•·]\s*/); out.how.genres = 'label text'; } }
  // genres that exist only as CSS classes of the post wrapper (WordPress: wp-manga-genre-seinen)
  if (cfg.genre_class_prefix) {
    const pre = cfg.genre_class_prefix;
    const el = document.querySelector('[class*="' + pre + '"]');
    if (el) {
      const small = ['of', 'the', 'and', 'a', 'in'];
      const extra = [...el.classList].filter(c => c.startsWith(pre)).map(c => c.slice(pre.length)
        .split('-').filter(Boolean).map(w => small.includes(w) ? w : w[0].toUpperCase() + w.slice(1)).join(' '));
      if (extra.length) { g = g.concat(extra); out.how.genres = (out.how.genres || '') + ' + classes'; }
    }
  }
  out.genres = g;

  // people, status, year
  const people = (sel, ldv, re, how) => {
    let v = all(sel).map(e => clean(e.textContent));
    if (v.length) { out.how[how] = sel; return v; }
    v = ldNames(ldv); if (v.length) { out.how[how] = 'json-ld'; return v; }
    v = labelLinks(re); if (v.length) { out.how[how] = 'label links'; return v; }
    const tx = labelText(re); if (tx) { out.how[how] = 'label text'; return [tx]; }
    const il = inlineText(inlineLabels[how] || ''); if (il) { out.how[how] = 'inline label'; return [il]; }
    return [];
  };
  const inlineLabels = {authors: 'authors?|writers?|story(?: by)?|original story|mangaka|created by',
                        artists: 'artists?|art(?: by)?|illustrators?|artwork'};
  out.authors = people(cfg.author_selector, item && item.author, /^(authors?|writers?|story( by)?|original story|mangaka|created by)\s*[:：]?$/i, 'authors');
  out.artists = people(cfg.artist_selector, item && item.illustrator, /^(artists?|art( by)?|illustrators?|artwork)\s*[:：]?$/i, 'artists');
  let st = all(cfg.status_selector).map(e => clean(e.textContent))[0] || labelText(/^status\s*[:：]?$/i);
  if (st) out.how.status = cfg.status_selector ? 'status_selector' : 'label'; out.status = st;
  let yr = all(cfg.year_selector).map(e => clean(e.textContent))[0] || labelText(/^(year|released?|release (year|date)|published|publication)\s*[:：]?$/i);
  if (yr) out.how.year = cfg.year_selector ? 'year_selector' : 'label'; out.year = yr;
  let ty = all(cfg.type_selector).map(e => clean(e.textContent))[0]
           || labelText(cfg.type_label ? new RegExp(cfg.type_label, 'i') : /^type\s*[:：]?$/i)
           || inlineText('type|format');
  if (ty) out.how.type = cfg.type_selector ? 'type_selector' : 'label'; out.type = ty;
  return out;
}
"""

STATUS_WORDS = re.compile(r"\b(ongoing|completed?|finished|hiatus|cancell?ed|dropped|releasing|publishing)\b", re.I)


def parse_page_meta(raw: dict, fallback_title: str) -> Meta:
    status = (STATUS_WORDS.search(raw.get("status") or "") or [""])[0]
    year = (re.search(r"\b(19|20)\d{2}\b", raw.get("year") or "") or [""])[0]
    typ = re.sub(r"[^a-z ]", "", (raw.get("type") or "").lower()).strip()
    genres = clean_list(raw.get("genres"), MAX_GENRES)
    if ((typ in LONG_STRIP_TYPES or any(g.lower() in LONG_STRIP_GENRES for g in genres))
            and not any(g.lower() == "long strip" for g in genres)):
        genres.append("Long Strip")
    return Meta(name=clean_name(raw.get("title") or fallback_title), type=typ,
                genres=genres,
                description=clean_description(raw.get("description") or ""),
                authors=[a for a in split_names(raw.get("authors") or []) if a.lower() not in PLACEHOLDER_NAMES],
                artists=[a for a in split_names(raw.get("artists") or []) if a.lower() not in PLACEHOLDER_NAMES],
                status=status.lower(), year=year)


JS_FIRST_CHAPTER = r"""
() => {
  const num = (s) => { const m = /chapter[-_\s\/]*(\d+(?:[.-]\d+)?)/i.exec(s); return m ? parseFloat(m[1].replace('-', '.')) : null; };
  const all = [...document.querySelectorAll('a[href]')].filter(a => !a.closest('header, nav, footer'));
  const start = all.find(a => /^(start reading|read first|first chapter|read now)/i.test((a.textContent || '').trim()));
  if (start) return start.href;
  const base = location.pathname.replace(/\/$/, '') + '/';
  const own = all.filter(a => a.pathname.startsWith(base));
  let best = null, bn = 1e9;
  for (const a of (own.length ? own : all)) { const n = num(a.href); if (n !== null && n < bn) { bn = n; best = a.href; } }
  return best;
}
"""

JS_PAGE_IMAGES = r"""
(sel) => [...document.querySelectorAll(sel || 'img')].map(i => ({
  src: i.currentSrc || i.getAttribute('data-src') || i.getAttribute('data-lazy-src') || i.src || '',
  w: i.naturalWidth || 0, h: i.naturalHeight || 0})).filter(i => i.src && !i.src.startsWith('data:'))
"""


def chapter_page_shape(page, cfg: dict, dbg: "MDbg") -> bool | None:
    """Open the series' first chapter and measure its images with manga_dl's image_size /
    LONG_STRIP_RATIO. True = vertical strip, False = paged, None = could not tell."""
    import statistics
    from manga_dl import LONG_STRIP_RATIO, image_size, site_config
    from manga_search import ev, load
    first = ev(page, JS_FIRST_CHAPTER)
    if not first:
        dbg.log("  page shape: no first-chapter link found")
        return None
    dbg.log(f"  page shape: opening {first}")
    load(page, first, False, None)
    sel = site_config(first).get("selector")
    for _ in range(8):                                   # lazy images load as the page scrolls
        ev(page, "() => window.scrollBy(0, window.innerHeight)")
        page.wait_for_timeout(350)
    imgs = ev(page, JS_PAGE_IMAGES, sel) or []
    if len(imgs) > 8:                                    # an even sample is enough
        imgs = [imgs[round(i * (len(imgs) - 1) / 7)] for i in range(8)]
    ratios = []
    for im in imgs:
        size = None
        try:
            resp = page.context.request.get(im["src"], headers={"Referer": first}, timeout=15000)
            if resp.ok:
                size = image_size(resp.body()[:262144])
        except Exception:
            pass
        if not size and im["w"] and im["h"]:             # header unreadable: use the size the browser decoded
            size = (im["w"], im["h"])
        if size and size[0] >= 200 and size[1] > 0:
            ratios.append(size[1] / size[0])
    if not ratios:
        dbg.log("  page shape: no measurable page images")
        return None
    med = statistics.median(ratios)
    dbg.log(f"  page shape: {len(ratios)} pages, median height/width {med:.2f} "
            f"(strip if >= {LONG_STRIP_RATIO}) -> {'Long Strip' if med >= LONG_STRIP_RATIO else 'paged'}")
    return med >= LONG_STRIP_RATIO


def page_meta(sctx, domain: str, url: str, cfg: dict, args, dbg: MDbg) -> Meta:
    from manga_search import ev, load
    page = sctx.new_page()
    try:
        load(page, url, args.headed, cfg.get("series_wait"))
        raw = None
        if cfg.get("page_json"):
            raw = ev(page, JS_PAGE_JSON, cfg["page_json"])
            if not raw:
                dbg.log(f"window.{cfg['page_json']} not found, using the generic reader")
        clicks = 0
        if not raw and not cfg.get("no_expand"):
            clicks = ev(page, JS_EXPAND_META, cfg.get("expand") or [])
            if clicks:
                page.wait_for_timeout(700)
        if not raw:
            raw = ev(page, JS_META, {k: cfg.get(k) for k in (
            "title_selector", "description_selector", "genre_selector", "author_selector",
                "artist_selector", "status_selector", "year_selector", "type_selector", "type_label", "description_exact", "genre_class_prefix")})
        if cfg.get("year_regex") and not re.search(r"\b(19|20)\d{2}\b", raw.get("year") or ""):
            m = re.search(cfg["year_regex"], page.content())
            if m:
                raw["year"] = m.group(1)
                raw.setdefault("how", {})["year"] = "year_regex"
        if cfg.get("type_url_regex") and not (raw.get("type") or "").strip():
            mt = re.search(cfg["type_url_regex"], url)        # type only shown in the series URL (...-manhwa)
            if mt:
                raw["type"] = mt.group(1)
                raw.setdefault("how", {})["type"] = "type_url_regex"
        desc_raw = raw.get("description") or ""
        if cfg.get("type_from_description") and not (raw.get("type") or "").strip():
            mt = re.search(cfg["type_from_description"], desc_raw, re.I)     # "(Source: WEBTOON)"
            if mt:
                raw["type"] = mt.group(1).lower().rstrip("s") if mt.group(1).lower().startswith("webtoon") else mt.group(1)
                raw.setdefault("how", {})["type"] = "type_from_description"
        for rx in cfg.get("description_strip") or []:         # site boilerplate around the synopsis
            desc_raw = re.sub(rx, "", desc_raw, count=1, flags=re.I | re.S)
        raw["description"] = desc_raw.strip()
        if cfg.get("no_artist"):                              # site has no artist field: ignore the generic guess
            raw["artists"] = []
        if cfg.get("no_author"):                              # site shows no author (a guess would be the site name)
            raw["authors"] = []
        if cfg.get("no_year"):                                # the shown year is the upload year, not the series'
            raw["year"] = ""
        dbg.log(f"series page: {page.url}  (clicked {clicks} 'more' button(s))")
        for k in ("title", "description", "genres", "authors", "artists", "status", "year", "type"):
            v = raw.get(k)
            dbg.log(f"  {k:<12} <- {raw.get('how', {}).get(k, '(nothing found)'):<22} {str(v)[:160]!r}")
        dbg.snap(page)
        # No type / Long Strip signal on the page: measure chapter 1's page shapes (same test as
        # manga_dl's cbz_page_shape: median height/width >= LONG_STRIP_RATIO means a vertical strip)
        strip = None
        typ0 = re.sub(r"[^a-z ]", "", (raw.get("type") or "").lower()).strip()
        has_signal = (typ0 in LONG_STRIP_TYPES
                      or any(str(g).lower() in LONG_STRIP_GENRES | {"long strip"} for g in raw.get("genres") or []))
        if cfg.get("long_strip"):
            strip = True
        elif cfg.get("page_ratio") and not has_signal:
            try:
                strip = chapter_page_shape(page, cfg, dbg)
            except Exception as e:
                dbg.log(f"  page-shape check failed: {type(e).__name__}: {str(e).splitlines()[0][:120]}")
    finally:
        page.close()
    m = parse_page_meta(raw, "")
    if strip and not any(g.lower() == "long strip" for g in m.genres):
        m.genres.append("Long Strip")
    m.url = url
    return m


def _slug_is_title(url: str, title: str) -> bool:
    """True when the last path segment of `url` is exactly the title as a slug (…/eleceed for "Eleceed")."""
    seg = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1].lower().split(".")[0]
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    return bool(slug) and seg == slug


def browser_site(sctx, domain: str, query: str, url: str | None, cfg: dict, args, dbg: MDbg) -> Meta:
    """Search `domain` for `query` (or take `url` as the series page) and read the series page."""
    score = 1.0
    title = ""
    if not url:
        from manga_search import run_site
        res = run_site(sctx, domain, query, args)         # series_per_site=0: no chapter lists
        if res.error:
            raise RuntimeError(res.error)
        if not res.series:
            return Meta(site=domain)
        for x in res.series[:8]:
            dbg.log(f"search result {x.title!r} ({x.score:.2f}) {x.url}")
        top = max(x.score for x in res.series)
        # several results with the same title score (a duplicate / broken listing next to the real page, as
        # zazamanga.com's "eleceedd" next to "eleceed"): read each and keep the one with the most info
        tied = [x for x in res.series if x.score >= top - TIE_MARGIN][:MAX_TIED]
        first = tied[0]
        url, score, title = first.url, first.score, first.title
        dbg.log(f"search matched {title!r} ({score:.2f}) {url}")
        if len(tied) > 1:
            exact = [x for x in tied if _slug_is_title(x.url, x.title)]
            if len(exact) == 1:                       # …/eleceed, not …/eleceedd
                url, score, title = exact[0].url, exact[0].score, exact[0].title
                dbg.log(f"  {len(tied)} results tie; using {url} (its URL slug is the title)")
                tied = []
        if len(tied) > 1:
            quiet = MDbg(False, dbg.tag)
            best_r = -1
            for x in tied:
                try:
                    mx = page_meta(sctx, domain, x.url, cfg, args, quiet)
                except Exception as e:
                    dbg.log(f"  tied result {x.url}: failed ({e})")
                    continue
                r = mx.richness()
                dbg.log(f"  tied result {x.title!r} ({x.score:.2f}) {x.url}: richness {r}")
                if r > best_r:
                    best_r, url, score, title = r, x.url, x.score, x.title
            dbg.log(f"  using {url}")
    m = page_meta(sctx, domain, url, cfg, args, dbg)
    m.site, m.score = domain, round(score, 3)
    m.name = m.name or clean_name(title)
    return m


# ---- driver -----------------------------------------------------------------
def _host(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def _ordered_domains(names: str | None, include_mirrors: bool) -> list[str]:
    from manga_search import select_sites
    doms = select_sites(names, include_mirrors)
    if not include_mirrors:        # mirrors only when named in full (--sites m.fanfox.net)
        wanted = [n.strip().lower() for n in (names or "").split(",") if n.strip()]
        doms = [d for d in doms if not meta_cfg(d).get("mirror_of") or d in wanted]
    return sorted(doms, key=lambda d: (not meta_cfg(d).get("handler"), d))   # API sites first


def fetch_all(query: str, sites: list[str] | None = None, urls: list[str] | None = None, *,
              stop_after: int | None = None, min_score: float = MIN_SCORE, headed: bool = False,
              debug: bool = False, profile: str | None = None, chrome: bool = False,
              cdp: str | None = None, launch: bool = False, browser_path: str | None = None,
              no_launch: bool = False, include_mirrors: bool = False) -> list[Meta]:
    """One Meta per site tried (named in `sites`, default every site), then one per URL in `urls`.
    Stops early once `stop_after` of them have usable info (default: 1 without `sites`, else all)."""
    jobs: list[tuple[str, str | None]] = []            # (domain, series url or None)
    if sites or not urls:
        known = [r["domain"] for r in supported_sites()]
        if sites and all(s in known for s in sites):
            doms = list(sites)
        else:
            doms = _ordered_domains(",".join(sites) if sites else None, include_mirrors)
        jobs += [(d, None) for d in doms]
    jobs += [(_host(u), u) for u in urls or []]
    if stop_after is None:
        stop_after = 0 if (sites or urls) else 1

    args = argparse.Namespace(headed=headed, debug=debug, profile=profile, min_score=min_score,
                         max_results=1, series_per_site=0, links=False, chrome=chrome, cdp=cdp,
                         launch=launch, browser_path=browser_path, no_launch=no_launch,
                         site_timeout=240)
    results: list[Meta] = []
    state = {"pw": None, "browser": None, "ctx": None, "proc": None}

    def need_browser(domain: str) -> bool:
        return not meta_cfg(domain).get("handler")

    def ensure_browser(domain: str):
        """Start playwright (once) and the shared browser, unless this site launches its own."""
        from playwright.sync_api import sync_playwright
        from manga_search import launch_for_cdp, open_browser, site_cfg
        if state["pw"] is None:
            state["pw"] = sync_playwright().start()
            if launch and not cdp:
                state["proc"], args.cdp = launch_for_cdp(args)
        explicit = bool(args.cdp or args.launch or args.no_launch)
        if state["ctx"] is None and (explicit or not site_cfg(domain).get("launch")):
            state["browser"], state["ctx"] = open_browser(state["pw"], args)

    try:
        for i, (domain, url) in enumerate(jobs, 1):
            cfg = meta_cfg(domain)
            print(f"[{i}/{len(jobs)}] {domain} ...", file=sys.stderr, flush=True)
            dbg = MDbg(debug, site_tag("https://" + domain))
            t0 = time.time()
            meta = Meta(site=domain)
            try:
                if cfg.get("handler") == "mangadex":
                    meta = (md_by_url(url) if url else md_search(query, min_score, dbg)) or Meta(site=domain)
                else:
                    ensure_browser(domain)
                    from manga_search import site_context
                    with site_context(state["pw"], state["ctx"], domain, args) as sctx:
                        meta = browser_site(sctx, domain, query, url, cfg, args, dbg)
                if url and not meta.url:
                    meta.url = url
                meta.site = domain
                if meta.name and not url and meta.score < min_score:
                    meta = Meta(site=domain)
            except Exception as e:
                first = (str(e).splitlines() or [""])[0]
                meta = Meta(site=domain, error=f"{type(e).__name__}: {first}"[:220])
                dbg.log(traceback.format_exc())
            meta.seconds = round(time.time() - t0, 1)
            dbg.save()
            tail = meta.error or ("usable" if meta.usable() else "found, but no genres/description read"
                                  if meta.name else "not found")
            print(f"      {tail}  ({meta.seconds:.0f}s)", file=sys.stderr)
            results.append(meta)
            got = sum(1 for r in results if r.usable())
            if stop_after and got >= stop_after and i < len(jobs):
                print(f"      {got} site(s) gave usable info - stopping "
                      f"({len(jobs) - i} not searched; --stop-after 0 tries all)", file=sys.stderr)
                break
    finally:
        try:
            if state["browser"] or state["ctx"]:
                (state["browser"] or state["ctx"]).close()
        except Exception:
            pass
        if state["pw"]:
            try:
                state["pw"].stop()
            except Exception:
                pass
        if state["proc"]:
            state["proc"].terminate()
    return results


def merge(metas: list[Meta]) -> dict:
    """One dict from several sites: for each field the first non-empty value, usable sites first."""
    order = [m for m in metas if m.usable()] + [m for m in metas if m.name and not m.usable()]
    if not order:
        return {}
    pick = lambda f: next((getattr(m, f) for m in order if getattr(m, f)), type(getattr(order[0], f))())
    return {"name": order[0].name, "genres": pick("genres"), "description": pick("description"),
            "authors": pick("authors"), "artists": pick("artists"), "status": pick("status"),
            "year": pick("year"), "site": order[0].site, "url": order[0].url,
            "sources": [m.site for m in order]}


def print_meta(m: Meta) -> None:
    print(f"name: {m.name}")
    print(f"genres: {', '.join(m.genres)}")
    print(f"description: {m.description}")
    if m.authors:
        print(f"author: {', '.join(m.authors)}")
    if m.artists:
        print(f"artist: {', '.join(m.artists)}")
    if m.status:
        print(f"status: {m.status}")
    if m.year:
        print(f"year: {m.year}")
    if m.type:
        print(f"type: {m.type}")
    print(f"source: {m.site}  {m.url}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Look up series info (name, genres, description) on the supported sites")
    ap.add_argument("query", nargs="*", help="series name (prompted if omitted and no --url)")
    ap.add_argument("--sites", nargs="+", metavar="SITE",
                    help="only these sites (substring match); commas and spaces both work")
    ap.add_argument("--url", action="append", metavar="URL", help="a series page to read (repeatable)")
    ap.add_argument("--stop-after", type=int, metavar="N",
                    help="stop once N sites gave usable info (default 1 without --sites, else 0 = all)")
    ap.add_argument("--json", metavar="FILE", help="write every result + a merged entry as JSON")
    ap.add_argument("--comicinfo", nargs="?", const="ComicInfo.xml", metavar="FILE",
                    help="also write the merged info as a ComicInfo.xml (default ./ComicInfo.xml)")
    ap.add_argument("--min-score", type=float, default=MIN_SCORE)
    ap.add_argument("--include-mirrors", action="store_true")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--profile", metavar="DIR")
    ap.add_argument("--chrome", action="store_true")
    ap.add_argument("--cdp", metavar="URL")
    ap.add_argument("--launch", action="store_true")
    ap.add_argument("--no-launch", action="store_true")
    ap.add_argument("--browser-path", metavar="EXE")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()

    names = [s for part in (args.sites or []) for s in part.split(",") if s.strip()]
    sites = [s.strip().lower() for s in names] or None
    query = " ".join(args.query).strip()
    if not query and not args.url:
        query = input("Series name: ").strip()
    if not query and not args.url:
        sys.exit("No series name given.")

    if sites:                       # --sites mangadex, mangafire -> domains; say which names matched nothing
        known = [r["domain"] for r in supported_sites()]
        doms = []                        # keep the order the user gave: it decides which site wins a merge
        for s in sites:       # mirrors (m.fanfox.net) only when named in full or with --include-mirrors
            doms += [d for d in known if s in d and d not in doms
                     and (args.include_mirrors or not meta_cfg(d).get("mirror_of") or d == s)]
        bad = [s for s in sites if not any(s in d for d in known)]
        if bad:
            print(f"unknown site(s): {', '.join(bad)}  (see: python manga_dl.py --sites)", file=sys.stderr)
        if not doms:
            sys.exit(1)
        sites = doms

    metas = fetch_all(query, sites, args.url, stop_after=args.stop_after, min_score=args.min_score,
                      headed=args.headed, debug=args.debug, profile=args.profile, chrome=args.chrome,
                      cdp=args.cdp, launch=args.launch, browser_path=args.browser_path,
                      no_launch=args.no_launch, include_mirrors=args.include_mirrors)

    shown = [m for m in metas if m.name and not m.error]
    for n, m in enumerate(shown):
        if n:
            print()
        print_meta(m)
    missing = [m.site for m in metas if not m.name and not m.error]
    errors = [m for m in metas if m.error]
    if missing:
        print("\nNot found on: " + ", ".join(missing), file=sys.stderr)
    for m in errors:
        print(f"{m.site}: {m.error}", file=sys.stderr)
    if any(site_meta_status(m.site) == "guess" for m in shown):
        print("\n[guess] = this site's metadata config isn't confirmed yet; if a field looks wrong run with "
              "--debug (see the docstring: TUNING A SITE).", file=sys.stderr)

    merged = merge(metas)
    if args.json:
        Path(args.json).write_text(json.dumps({"query": query, "sites": [asdict(m) for m in metas],
                                               "merged": merged}, indent=2, ensure_ascii=False) + "\n",
                                   encoding="utf-8")
        print(f"\nwrote {args.json}", file=sys.stderr)
    if args.comicinfo and merged:
        from manga_dl import comicinfo_xml
        Path(args.comicinfo).write_bytes(comicinfo_xml(merged, "1"))
        print(f"wrote {args.comicinfo} (chapter number 1: edit <Number>)", file=sys.stderr)
    sys.exit(0 if merged else 1)


if __name__ == "__main__":
    main()
