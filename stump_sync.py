#!/usr/bin/env python3
r"""
stump_sync.py - helper for mangacli.sh: folder naming, library permissions and Discord notifications

(Stump scans the library folder by itself, so nothing here talks to Stump.)

SUBCOMMANDS
    folder    STUMP_DIR TITLE [--info FILE]    print the series folder name to use (the ComicInfo series name,
                                               made filename-safe; an existing folder that matches ignoring
                                               case and punctuation is reused)

    template  STUMP_DIR TITLE [TITLE ...]      if the series already has a folder in the library (matched ignoring
                                               case and punctuation against any of the titles), print the path of
                                               its first chapter .cbz that has a ComicInfo.xml (exit 1, prints
                                               nothing, when there is none). mangacli.sh clones that ComicInfo.xml
                                               into every new chapter instead of fetching series info again

    perms     --url URL                        ping the permissions service on the library host (stump_perms_server.py);
                                               the token, if any, is read from STUMP_PERMS_TOKEN

    notify    --title T --new LABEL [LABEL ...] [--webhook URL] [--name Mangarr] [--no-cover]
                                               post a "Files updated/added" embed to a Discord webhook, with the
                                               cover fetched from MangaDex when a title match is found

    Settings are read from the environment, and from stump.env next to this script if it exists
    (variables already set in the environment win): STUMP_PERMS_TOKEN, DISCORD_WEBHOOK,
    DISCORD_AVATAR_URL (optional).
    (An old komga.env file and KOMGA_* names are still read if present; STUMP_* wins.)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path


def _load_env_file() -> None:
    for fname in ("stump.env", "komga.env"):          # komga.env = old name, read second
        f = Path(__file__).with_name(fname)
        if not f.is_file():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip().removeprefix("export ").strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip("'\""))
    for k, v in list(os.environ.items()):              # old KOMGA_* names -> STUMP_*
        if k.startswith("KOMGA_"):
            os.environ.setdefault("STUMP_" + k[6:], v)


_load_env_file()

def sanitize(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", name or "")
    return re.sub(r"\s+", " ", name).strip(" .") or "series"


def load_info(path: str | None) -> dict:
    """Series info written by manga_metadata.py --json (its "merged" entry) or a flat dict."""
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data.get("merged", data) if isinstance(data, dict) else {}


def _fkey(name: str) -> str:
    """Folder-matching key: lowercase, punctuation/spaces/dashes dropped (unicode-aware), so
    'Wistoria Wand and Sword' == 'Wistoria - Wand and Sword' == 'Wistoria: Wand and Sword'."""
    return re.sub(r"[\W_]+", "", (name or "").casefold())


def cmd_folder(a) -> int:
    info_name = load_info(a.info).get("name")
    name = sanitize(info_name or a.title)
    # try the ComicInfo name first, then the title that was searched for
    keys = [k for k in dict.fromkeys(_fkey(n) for n in (info_name, a.title) if n) if k]
    try:
        dirs = [p for p in Path(a.dir).iterdir() if p.is_dir()]
        match = next((p for p in dirs if p.name.lower() == name.lower()), None)   # exact (case-insens.)
        for k in keys:
            if match:
                break
            match = next((p for p in dirs if _fkey(p.name) == k), None)           # ignoring punctuation
        if match:
            name = match.name
    except OSError:
        pass
    print(name)
    return 0


def cmd_template(a) -> int:
    keys = [k for k in dict.fromkeys(_fkey(t) for t in a.titles) if k]
    try:
        dirs = sorted(p for p in Path(a.dir).iterdir() if p.is_dir())
    except OSError:
        return 1
    for k in keys:
        for d in dirs:
            if _fkey(d.name) != k:
                continue
            for cbz in sorted(d.glob("*.cbz")):            # Chapter 001.cbz sorts first (zero-padded)
                try:
                    with zipfile.ZipFile(cbz) as zf:
                        if "ComicInfo.xml" in zf.namelist():
                            print(cbz)
                            return 0
                except Exception:
                    continue
    return 1


def cmd_perms(a) -> int:
    headers = {"Accept": "application/json"}
    if os.environ.get("STUMP_PERMS_TOKEN"):
        headers["X-Token"] = os.environ["STUMP_PERMS_TOKEN"]
    req = urllib.request.Request(a.url, method="POST", data=b"", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=a.timeout) as resp:
            res = json.loads(resp.read() or b"{}")
        print("Permissions: " + (res.get("message") or "ok"))
        return 0
    except urllib.error.HTTPError as e:
        hint = " (wrong STUMP_PERMS_TOKEN?)" if e.code == 401 else ""
        print(f"Permissions: HTTP {e.code}{hint} {e.read()[:200].decode(errors='replace')}", file=sys.stderr)
    except Exception as e:
        print(f"Permissions: {type(e).__name__}: {e}", file=sys.stderr)
    return 1


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def mangadex_cover(title: str) -> str:
    """Cover URL of the best MangaDex match for TITLE, or '' if nothing matches."""
    qs = [("title", title), ("limit", "5"), ("includes[]", "cover_art")]
    qs += [("contentRating[]", r) for r in ("safe", "suggestive", "erotica", "pornographic")]
    req = urllib.request.Request("https://api.mangadex.org/manga?" + urllib.parse.urlencode(qs),
                                 headers={"User-Agent": "Mangarr/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        results = json.loads(resp.read()).get("data", [])
    want = _norm(title)

    def names(m):
        at = m["attributes"]
        out = list((at.get("title") or {}).values())
        for alt in at.get("altTitles") or []:
            out += list(alt.values())
        return {_norm(n) for n in out if n}

    best = next((m for m in results if want in names(m)), None)
    if best is None:   # looser: one name contains the other
        best = next((m for m in results
                     if any(len(n) >= 8 and (n in want or want in n) for n in names(m))), None)
    if best is None:
        return ""
    for rel in best.get("relationships", []):
        if rel.get("type") == "cover_art" and rel.get("attributes", {}).get("fileName"):
            return f"https://uploads.mangadex.org/covers/{best['id']}/{rel['attributes']['fileName']}.256.jpg"
    return ""


def cmd_notify(a) -> int:
    hook = a.webhook or os.environ.get("DISCORD_WEBHOOK", "")
    if not hook:
        print("Discord: no webhook (set DISCORD_WEBHOOK in stump.env or pass --webhook)", file=sys.stderr)
        return 1
    items = a.new[:25]
    lines = [f"• 🆕 `{i}`" for i in items]
    if len(a.new) > len(items):
        lines.append(f"…and {len(a.new) - len(items)} more")
    embed = {"title": a.title, "color": 0x3BA55D,
             "fields": [{"name": "Files updated/added", "value": "\n".join(lines)[:1024]}],
             "timestamp": datetime.now(timezone.utc).isoformat()}
    if not a.no_cover:
        try:
            cover = mangadex_cover(a.title)
            if cover:
                embed["thumbnail"] = {"url": cover}
        except Exception as e:
            print(f"Discord: cover lookup failed ({type(e).__name__}: {e})", file=sys.stderr)
    payload = {"username": a.name, "embeds": [embed]}
    if os.environ.get("DISCORD_AVATAR_URL"):
        payload["avatar_url"] = os.environ["DISCORD_AVATAR_URL"]
    req = urllib.request.Request(hook, method="POST", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "Mangarr/1.0"})   # default Python UA gets 403'd
    try:
        urllib.request.urlopen(req, timeout=20).read()
        print(f"Discord: notified ({len(a.new)} new)")
        return 0
    except urllib.error.HTTPError as e:
        print(f"Discord: HTTP {e.code} {e.read()[:200].decode(errors='replace')}", file=sys.stderr)
    except Exception as e:
        print(f"Discord: {type(e).__name__}: {e}", file=sys.stderr)
    return 1


def main() -> None:
    ap = argparse.ArgumentParser(description="Stump helper for mangacli.sh")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("folder")
    p.add_argument("dir")
    p.add_argument("title")
    p.add_argument("--info")
    p.set_defaults(fn=cmd_folder)
    p = sub.add_parser("template")
    p.add_argument("dir")
    p.add_argument("titles", nargs="+")
    p.set_defaults(fn=cmd_template)
    p = sub.add_parser("perms")
    p.add_argument("--url", required=True)
    p.add_argument("--timeout", type=int, default=120)
    p.set_defaults(fn=cmd_perms)
    p = sub.add_parser("notify")
    p.add_argument("--title", required=True)
    p.add_argument("--new", nargs="+", required=True, help="labels, e.g. 'Chapter 058' 'Chapter 059' or 'Volume 01'")
    p.add_argument("--webhook", default="")
    p.add_argument("--name", default="Mangarr")
    p.add_argument("--no-cover", action="store_true")
    p.set_defaults(fn=cmd_notify)
    a = ap.parse_args()
    sys.exit(a.fn(a))


if __name__ == "__main__":
    main()
