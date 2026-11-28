#!/usr/bin/env python3
r"""
komga_sync.py - helper for mangacli.sh: folder naming, reading direction, and telling Komga about a series

SUBCOMMANDS
    folder    KOMGA_DIR TITLE [--info FILE]    print the series folder name to use (the ComicInfo series name,
                                               made filename-safe; an existing folder that matches ignoring
                                               case is reused)
    direction --info FILE                      print WEBTOON (long strip), RIGHT_TO_LEFT (everything else) or
                                               nothing (series info has no genres, so it can't be told)
    sync      --url URL --user U --series-dir DIR [--direction D] [--wait SECS]
                                               trigger a scan of the Komga library that holds DIR, wait for the
                                               series to show up, then set its reading direction and lock it
                                               (so a later rescan doesn't change it back)

    perms     --url URL                        ping the permissions service on the library host (komga_perms_server.py);
                                               the token, if any, is read from KOMGA_PERMS_TOKEN

    notify    --title T --new LABEL [LABEL ...] [--webhook URL] [--name Mangarr] [--no-cover]
                                               post a "Files updated/added" embed to a Discord webhook, with the
                                               cover fetched from MangaDex when a title match is found

    Settings are read from the environment, and from komga.env next to this script if it exists
    (variables already set in the environment win): KOMGA_PASS, KOMGA_LIBRARY, KOMGA_PERMS_TOKEN,
    DISCORD_WEBHOOK, DISCORD_AVATAR_URL (optional).
    The Komga password is read from the KOMGA_PASS environment variable (never from the command line).
    KOMGA_LIBRARY (library id or name) overrides the automatic library choice.

HOW THE LIBRARY IS CHOSEN
    Komga reports each library's root path. The series folder is matched against it; if the paths differ
    (Komga in Docker with a different mount) and the server has only one library, that one is used.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def _load_env_file() -> None:
    f = Path(__file__).with_name("komga.env")
    if not f.is_file():
        return
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip().removeprefix("export ").strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip("'\""))


_load_env_file()

LONG_STRIP_GENRES = {"long strip", "webtoon"}      # same meaning as manga_dl.py
DIRECTIONS = {"WEBTOON", "RIGHT_TO_LEFT", "LEFT_TO_RIGHT", "VERTICAL"}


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


def direction_for(info: dict) -> str:
    genres = {g.strip().lower() for g in info.get("genres") or [] if g}
    if not genres:
        return ""
    return "WEBTOON" if genres & LONG_STRIP_GENRES else "RIGHT_TO_LEFT"


def cmd_folder(a) -> int:
    name = sanitize(load_info(a.info).get("name") or a.title)
    try:
        for p in Path(a.dir).iterdir():
            if p.is_dir() and p.name.lower() == name.lower():
                name = p.name
                break
    except OSError:
        pass
    print(name)
    return 0


def cmd_direction(a) -> int:
    print(direction_for(load_info(a.info)))
    return 0


def _under(path: str, root: str) -> bool:
    path, root = os.path.normpath(path), os.path.normpath(root)
    return bool(root) and (path == root or path.startswith(root.rstrip("/") + "/"))


def cmd_sync(a) -> int:
    base = a.url.rstrip("/")
    token = base64.b64encode(f"{a.user}:{os.environ.get('KOMGA_PASS', '')}".encode()).decode()

    def call(method: str, path: str, body: dict | None = None):
        req = urllib.request.Request(
            base + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Basic {token}", "Accept": "application/json",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
        return json.loads(raw) if raw else None

    try:
        libs = call("GET", "/api/v1/libraries") or []
        series_dir = os.path.abspath(a.series_dir)
        want = os.environ.get("KOMGA_LIBRARY", "").strip()
        if want:
            lib = next((l for l in libs if want in (l["id"], l["name"])), None)
        else:
            cands = [l for l in libs if _under(series_dir, l.get("root", ""))]
            if not cands:
                # Komga sees the library at another path (Docker / LXC mount, e.g. /data/Manga vs
                # /mnt/storage/Komga/Manga): match the library whose folder name equals the folder that
                # holds the series folders here ("Manga")
                parent = os.path.basename(os.path.dirname(series_dir))
                cands = [l for l in libs if os.path.basename((l.get("root") or "").rstrip("/")) == parent]
                if len(cands) != 1:
                    cands = []
            lib = max(cands, key=lambda l: len(l["root"])) if cands else (libs[0] if len(libs) == 1 else None)
        if lib is None:
            print("Komga: couldn't tell which library holds this folder. Libraries: "
                  + ", ".join(f"{l['name']} ({l.get('root')})" for l in libs)
                  + "  - set KOMGA_LIBRARY to one of them.", file=sys.stderr)
            return 1

        call("POST", f"/api/v1/libraries/{lib['id']}/scan")
        print(f"Komga: scanning library '{lib['name']}'")

        folder = Path(series_dir).name.lower()

        def find_series():
            q = urllib.parse.quote(Path(series_dir).name)
            pages = [f"/api/v1/series?library_id={lib['id']}&search={q}&size=100"]
            for path in pages:                        # by name first, then the whole library
                for s in (call("GET", path) or {}).get("content", []):
                    if os.path.basename((s.get("url") or "").rstrip("/")).lower() == folder:
                        return s
            page = 0
            while True:
                res = call("GET", f"/api/v1/series?library_id={lib['id']}&size=500&page={page}") or {}
                for s in res.get("content", []):
                    if os.path.basename((s.get("url") or "").rstrip("/")).lower() == folder:
                        return s
                page += 1
                if res.get("last", True) or page > 40:
                    return None

        series, deadline = None, time.time() + a.wait
        while series is None and time.time() < deadline:
            series = find_series()
            if series is None:
                time.sleep(3)
        if series is None:
            print(f"Komga: scan started, but the series didn't appear within {a.wait}s. "
                  "Set its reading direction once it shows up (re-run later, or edit it in Komga).",
                  file=sys.stderr)
            return 1

        if a.direction:
            call("PATCH", f"/api/v1/series/{series['id']}/metadata",
                 {"readingDirection": a.direction, "readingDirectionLock": True})
            print(f"Komga: '{series.get('name') or folder}' reading direction set to {a.direction} (locked)")
        else:
            print(f"Komga: '{series.get('name') or folder}' found; reading direction left as it is")
        return 0
    except urllib.error.HTTPError as e:
        hint = " (wrong user or password?)" if e.code in (401, 403) else ""
        print(f"Komga: HTTP {e.code} from {e.url}{hint} {e.read()[:200].decode(errors='replace')}",
              file=sys.stderr)
    except Exception as e:
        print(f"Komga: {type(e).__name__}: {e}", file=sys.stderr)
    return 1


def cmd_perms(a) -> int:
    headers = {"Accept": "application/json"}
    if os.environ.get("KOMGA_PERMS_TOKEN"):
        headers["X-Token"] = os.environ["KOMGA_PERMS_TOKEN"]
    req = urllib.request.Request(a.url, method="POST", data=b"", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=a.timeout) as resp:
            res = json.loads(resp.read() or b"{}")
        print("Permissions: " + (res.get("message") or "ok"))
        return 0
    except urllib.error.HTTPError as e:
        hint = " (wrong KOMGA_PERMS_TOKEN?)" if e.code == 401 else ""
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
        print("Discord: no webhook (set DISCORD_WEBHOOK in komga.env or pass --webhook)", file=sys.stderr)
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
    ap = argparse.ArgumentParser(description="Komga helper for mangacli.sh")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("folder")
    p.add_argument("dir")
    p.add_argument("title")
    p.add_argument("--info")
    p.set_defaults(fn=cmd_folder)
    p = sub.add_parser("direction")
    p.add_argument("--info", required=True)
    p.set_defaults(fn=cmd_direction)
    p = sub.add_parser("sync")
    p.add_argument("--url", required=True)
    p.add_argument("--user", required=True)
    p.add_argument("--series-dir", required=True)
    p.add_argument("--direction", default="", choices=sorted(DIRECTIONS) + [""])
    p.add_argument("--wait", type=int, default=90, help="seconds to wait for the series to appear")
    p.set_defaults(fn=cmd_sync)
    p = sub.add_parser("perms")
    p.add_argument("--url", required=True)
    p.add_argument("--timeout", type=int, default=120)
    p.set_defaults(fn=cmd_perms)
    p = sub.add_parser("notify")
    p.add_argument("--title", required=True)
    p.add_argument("--new", nargs="+", required=True, help="labels, e.g. Ch.058 Ch.059 or Vol.01")
    p.add_argument("--webhook", default="")
    p.add_argument("--name", default="Mangarr")
    p.add_argument("--no-cover", action="store_true")
    p.set_defaults(fn=cmd_notify)
    a = ap.parse_args()
    sys.exit(a.fn(a))


if __name__ == "__main__":
    main()
