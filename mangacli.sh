#!/usr/bin/env bash
# mangacli.sh - search a manga on 5 sites, pick up to 3 to download from, pick the metadata site,
#               pick chapters, download to ./downloads (and into the Stump library)
#
#   ./mangacli.sh
#   ./mangacli.sh --sites mangafire,bato1 "solo leveling"    # only search those sites (substring match)
#
# Flow: ask for a name -> manga_search.py finds up to 5 sources (best speed score first, see test_sites.py)
#       -> tick up to 3 sources to download from -> pick the site the series info (ComicInfo.xml) comes from
#       -> tick chapters (all are ticked to start; the "Custom" row at the top takes ranges like 1-3,5,6,7-10) -> manga_dl.py downloads them with a live progress list.
#
# Downloading: every chosen site gets its own pool of JOBS parallel downloads (default 3), so 3 sites = 9 at once.
# The chapters sit on one shared board (the union of what the chosen sites have, so 105 if one site stops at 103
# and another reaches 105). Whenever a site has a free worker it claims the next unclaimed chapter it can get,
# so faster sites take more. Chapters only one site has are taken by that site first. A chapter that fails goes
# straight back on the board for a different site; once every site that has it has failed, it waits for the
# slower one-at-a-time retry rounds. Sites that need a shared browser profile (Cloudflare) run one chapter at a time.
#
# The source list shows the newest chapter of the series (overall and per site) before you choose.
# If the series already has a folder in the Stump library, its first chapter's ComicInfo.xml is cloned into each
# new chapter (only <Number> and the "source: <site>" line change) and the series-info screen is skipped.
#
# On the "series info" screen you can also pick "custom folder": browse (starts in STUMP_DIR) to a folder with existing .cbz files; the first
# ComicInfo.xml found there is cloned into each new chapter and the new chapters are saved into that folder.
# If the folder has no ComicInfo.xml (or isn't a folder) the series-info question is asked again.
#
# Keep this file next to manga_dl.py, manga_search.py and supported_sites.json.
#
# Optional environment variables:
#   PYTHON       python to use                      (default: python3)
#   DL_DIR       download folder                    (default: ./downloads)
#   FIND_SITES   sources to look for in the search  (default: 5)
#   MAX_SITES    most sites you can download from   (default: 3)
#   SEARCH_ARGS  extra flags for manga_search.py    e.g. SEARCH_ARGS="--stop-after 0"
#   SEARCH_JOBS  sites searched at the same time    (default: 2; 1 = one after the other)
#   DL_ARGS      extra flags for manga_dl.py        e.g. DL_ARGS="--profile cf_profile"
#                (--profile means ONE shared browser profile, so everything then runs one at a time)
#   JOBS         chapters downloaded in parallel PER SITE   (default: 3)
#   COMICINFO    0 = don't add ComicInfo.xml to the .cbz files   (default: 1)
#   META_ARGS    extra flags for manga_metadata.py  e.g. META_ARGS="--min-score 0.6"
#   RETRIES      how many times failed chapters are retried, one at a time   (default: 2, 0 = off)
#   RETRY_WAIT   seconds to wait before each retry round                     (default: 30)
#   STUMP_DIR    Stump library folder the series folders go into   (default: /mnt/storage/Books/Manga)
#
# ComicInfo.xml (series name, summary, genres) comes from manga_metadata.py: the site you pick on the
# "series info" screen (any of the 5 found, or MangaDex by name); if it gives nothing, MangaDex is tried.
# Needs manga_metadata.py next to this file.
#
# Stump: when STUMP_DIR exists, each chapter is moved to  STUMP_DIR/<series>/Chapter NNN.cbz . Stump scans the
# library folder itself, so it is not told anything. Needs stump_sync.py next to this file. Settings can live
# in stump.env next to this file (chmod 600 it), one per line:
#     STUMP_DIR=/mnt/storage/Books/Manga
# Permissions: if STUMP_PERMS_URL is set (stump.env), the stump-perms service on the library host is pinged
# after the files are moved, so Stump can read them, e.g.
#     STUMP_PERMS_URL='http://192.168.0.229:8765/fix'
#     STUMP_PERMS_TOKEN='token printed by install_stump_perms.sh'
# Discord: set DISCORD_WEBHOOK='https://discord.com/api/webhooks/...' in stump.env to get a notification
# after new chapters are added (optional: DISCORD_AVATAR_URL).

if (( BASH_VERSINFO[0] < 4 )); then
  echo "mangacli.sh needs bash 4 or newer." >&2
  exit 1
fi
if [[ ! -t 0 || ! -t 1 ]]; then
  echo "mangacli.sh is interactive; run it in a terminal." >&2
  exit 1
fi

# Everything below is wrapped in one { ... } group so bash reads the WHOLE script before running it.
# Bash normally reads a script as it goes, so replacing/editing mangacli.sh during a long download
# makes it resume at a stale offset and die with a random "syntax error near unexpected token".
{
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

# Use the project's venv (where playwright lives) automatically, no manual activate needed.
# Order: $PYTHON if set, an already-active venv, ./venv, ./.venv, then plain python3.
if [[ -z ${PYTHON:-} ]]; then
  if [[ -n ${VIRTUAL_ENV:-} ]]; then
    PYTHON="$VIRTUAL_ENV/bin/python"
  elif [[ -x venv/bin/python ]]; then
    PYTHON="$SCRIPT_DIR/venv/bin/python"
  elif [[ -x .venv/bin/python ]]; then
    PYTHON="$SCRIPT_DIR/.venv/bin/python"
  else
    PYTHON=python3
  fi
fi
DL_DIR="${DL_DIR:-./downloads}"
SEARCH_ARGS="${SEARCH_ARGS:-}"
SEARCH_JOBS="${SEARCH_JOBS:-2}"    # sites searched at once
[[ $SEARCH_JOBS =~ ^[1-9][0-9]*$ ]] || SEARCH_JOBS=2
JOBS="${JOBS:-3}"                # parallel chapters PER SITE
FIND_SITES="${FIND_SITES:-6}"    # sources the search looks for
MAX_SITES="${MAX_SITES:-4}"      # most sites you can download from
DL_ARGS="${DL_ARGS:-}"
COMICINFO="${COMICINFO:-1}"
META_ARGS="${META_ARGS:-}"
RETRIES="${RETRIES:-2}"          # extra rounds for failed chapters (0 = off)
RETRY_WAIT="${RETRY_WAIT:-30}"    # seconds to wait before each retry round (sites throttle fast downloads)
# shellcheck disable=SC1091
[[ -f stump.env ]] && source stump.env
[[ -f komga.env ]] && source komga.env   # old name, still read if present (STUMP_* wins)
# old KOMGA_* names still work: STUMP_X falls back to KOMGA_X
for _v in DIR PERMS_URL PERMS_TOKEN; do
  _old="KOMGA_$_v"; _new="STUMP_$_v"
  [[ -z ${!_new:-} && -n ${!_old:-} ]] && printf -v "$_new" '%s' "${!_old}"
done
STUMP_DIR="${STUMP_DIR:-/mnt/storage/Books/Manga}"
STUMP_PERMS_URL="${STUMP_PERMS_URL:-}"
export STUMP_PERMS_TOKEN="${STUMP_PERMS_TOKEN:-}"

for f in manga_dl.py manga_search.py; do
  [[ -f $f ]] || { echo "Missing $f next to mangacli.sh" >&2; exit 1; }
done

BOLD=$'\e[1m'; DIM=$'\e[2m'; RED=$'\e[31m'; GRN=$'\e[32m'; YEL=$'\e[33m'
CYN=$'\e[36m'; REV=$'\e[7m'; RST=$'\e[0m'

JSON=""
METAJSON=""
LOGTMP=""
PID=()
cleanup() {
  local p
  for p in "${PID[@]}"; do [[ -n $p ]] && kill "$p" 2>/dev/null; done
  printf '\e[?25h\e[?7h'
  [[ -n $LOGTMP ]] && rm -rf "$LOGTMP"
  [[ -n $JSON ]] && rm -f "$JSON"
  [[ -n $METAJSON ]] && rm -f "$METAJSON"
}
trap cleanup EXIT
trap 'echo; exit 130' INT TERM

# ---- tiny frame renderer: build a block of lines, redraw it in place ---------
FRAME=""; FRAME_LINES=0; LINES_SHOWN=0; ROWS=24; COLS=80

_TS_AT=-1
term_size() {
  local r c
  (( SECONDS == _TS_AT )) && return          # asking the terminal forks `stty`: once a second is plenty
  _TS_AT=$SECONDS
  read -r r c < <(stty size 2>/dev/null) && { ROWS=$r; COLS=$c; }
  (( ROWS < 10 )) && ROWS=10
  (( COLS < 40 )) && COLS=40
}
frame_start() { FRAME=""; FRAME_LINES=0; term_size; }
emit() { FRAME+="$1"$'\e[K\n'; FRAME_LINES=$((FRAME_LINES + 1)); }
frame_flush() {
  (( LINES_SHOWN )) && printf '\e[%dA' "$LINES_SHOWN"
  printf '\r%s\e[J' "$FRAME"
  LINES_SHOWN=$FRAME_LINES
}
frame_erase() {
  (( LINES_SHOWN )) && printf '\e[%dA\r\e[J' "$LINES_SHOWN"
  LINES_SHOWN=0
}
fit() {  # fit TEXT WIDTH -> TEXT cut to WIDTH characters
  local s=$1 w=$2
  (( w < 8 )) && w=8
  (( ${#s} > w )) && s="${s:0:w-1}…"
  printf '%s' "$s"
}

# fork-free versions of fit / pad_num for the redraw loops (result in FITV / PADV instead of stdout;
# $(...) forks a subshell, and doing that for every visible row on every keypress made scrolling lag)
FITV=""; PADV=""
fitv() { local s=$1 w=$2; (( w < 8 )) && w=8; (( ${#s} > w )) && s="${s:0:w-1}…"; FITV=$s; }
padv() {
  local w=${1%%.*} f=""
  [[ $1 == *.* ]] && f=".${1#*.}"
  if [[ $w =~ ^[0-9]+$ ]]; then printf -v PADV '%03d%s' "$((10#$w))" "$f"; else PADV=$1; fi
}

# ---- keyboard ----------------------------------------------------------------
KEY=""
read_key() {
  local k rest="" more=""
  IFS= read -rsn1 k || { KEY=$'\e'; return; }
  if [[ $k == $'\e' ]]; then
    IFS= read -rsn2 -t 0.05 rest || true
    if [[ $rest =~ [0-9]$ ]]; then
      IFS= read -rsn1 -t 0.05 more || true
      rest+=$more
    fi
    k+=$rest
  fi
  KEY=$k            # Enter arrives as the empty string
}

MOVED=0
pad_num3() {  # 1 -> 001, 143.5 -> 143.5, 7.5 -> 007.5 (file names: Chapter 001.cbz)
  local w=${1%%.*} f=""
  [[ $1 == *.* ]] && f=".${1#*.}"
  [[ $w =~ ^[0-9]+$ ]] && printf '%03d%s' "$((10#$w))" "$f" || printf '%s' "$1"
}

pad_num() {  # 1 -> 001, 12.5 -> 012.5, 131 -> 131 (same as manga_dl.py, 3 digits like the Stump files)
  pad_num3 "$1"
}

# ---- 1. ask for the name -----------------------------------------------------
# usage: ./mangacli.sh [--sites a,b] [manga name]     (--sites: only search these sites, substring match)
SITES_ARG=""; _words=()
while (( $# )); do
  case $1 in
    --sites|-s) SITES_ARG="${2:-}"; shift; (( $# )) && shift ;;
    --sites=*)  SITES_ARG="${1#--sites=}"; shift ;;
    -h|--help)  echo "usage: ./mangacli.sh [--sites a,b] [manga name]"; exit 0 ;;
    *)          _words+=("$1"); shift ;;
  esac
done
SITES_ARG="${SITES_ARG// /}"
QUERY="${_words[*]}"
if [[ -n $SITES_ARG ]]; then       # only the named sites are searched: look at all of them, show every hit
  _n=$(awk -F, '{print NF}' <<< "$SITES_ARG")
  (( _n > FIND_SITES )) && FIND_SITES=$_n
fi
if [[ -z $QUERY ]]; then
  read -r -p "${BOLD}Manga name:${RST} " QUERY
fi
QUERY="${QUERY#"${QUERY%%[![:space:]]*}"}"; QUERY="${QUERY%"${QUERY##*[![:space:]]}"}"
[[ -n $QUERY ]] || { echo "No name given."; exit 1; }

# ---- 2. search ---------------------------------------------------------------
JSON="$(mktemp "${TMPDIR:-/tmp}/mangacli.XXXXXX.json")"
echo
if [[ -n $SITES_ARG ]]; then
  echo "${DIM}Searching only: $SITES_ARG ($SEARCH_JOBS at a time) ...${RST}"
  _site_flags=(--sites "$SITES_ARG" --stop-after 0)
else
  echo "${DIM}Searching supported sites, $SEARCH_JOBS at a time (stops after $FIND_SITES sources have it)...${RST}"
  _site_flags=(--stop-after "$FIND_SITES")
fi
# shellcheck disable=SC2086
"$PYTHON" manga_search.py "$QUERY" "${_site_flags[@]}" --workers "$SEARCH_JOBS" $SEARCH_ARGS --json "$JSON" >/dev/null </dev/null
if [[ ! -s $JSON ]]; then
  echo "${RED}Search failed or found nothing.${RST} Run:  $PYTHON manga_search.py \"$QUERY\"  to see why." >&2
  exit 1
fi

SRC_CNT=(); SRC_DOM=(); SRC_URL=(); SRC_TITLE=(); SRC_SCORE=(); SRC_LATEST=()
while IFS=$'\t' read -r cnt dom score latest url title; do
  SRC_CNT+=("$cnt"); SRC_DOM+=("$dom"); SRC_SCORE+=("$score"); SRC_LATEST+=("$latest")
  SRC_URL+=("$url"); SRC_TITLE+=("$title")
done < <("$PYTHON" - "$JSON" "$FIND_SITES" <<'PY'
import json, sys
from site_scores import site_score      # speed scores from test_sites.py (0 = not tested)

def val(n):
    try:
        return float(n)
    except (TypeError, ValueError):
        return -1.0

rows = []
for r in json.load(open(sys.argv[1], encoding="utf-8")):
    if r.get("error") or not r.get("series"):
        continue
    s = r["series"][0]
    if s.get("chapter_count", 0) > 0:
        chs = s.get("chapters") or []
        latest = max(chs, key=lambda c: val(c["number"]))["number"] if chs else "-"   # newest chapter number
        rows.append((s["chapter_count"], r["domain"], latest, s.get("url", "").replace("\t", ""),
                     s["title"].replace("\t", " ")))
rows.sort(key=lambda x: (-site_score(x[1]), -x[0]))      # best score first, then most chapters
for c, d, l, u, t in rows[:int(sys.argv[2])]:
    print(f"{c}\t{d}\t{site_score(d):.2f}\t{l}\t{u}\t{t}")
PY
)

# newest chapter across all the sources found (the first, i.e. fastest, site wins a tie)
NEWEST=""; NEWEST_DOM=""
for ((i = 0; i < ${#SRC_DOM[@]}; i++)); do
  [[ ${SRC_LATEST[i]} == - ]] && continue
  if [[ -z $NEWEST ]] || awk -v a="${SRC_LATEST[i]}" -v b="$NEWEST" 'BEGIN { exit !(a + 0 > b + 0) }'; then
    NEWEST=${SRC_LATEST[i]}; NEWEST_DOM=${SRC_DOM[i]}
  fi
done

if (( ${#SRC_DOM[@]} == 0 )); then
  echo "${RED}No source with readable chapters for \"$QUERY\".${RST}" >&2
  exit 1
fi
[[ $MAX_SITES =~ ^[1-9][0-9]*$ ]] || MAX_SITES=3

# ---- 3. pick the sites to download from (up to MAX_SITES) --------------------
open_url() {  # open a link in the default browser; returns 1 if there is no way to do it here
  local u=$1
  [[ -n $u ]] || return 1
  if   command -v xdg-open >/dev/null 2>&1; then nohup xdg-open "$u" >/dev/null 2>&1 &
  elif command -v open     >/dev/null 2>&1; then open "$u" >/dev/null 2>&1 &
  elif command -v wslview  >/dev/null 2>&1; then wslview "$u" >/dev/null 2>&1 &
  elif command -v cmd.exe  >/dev/null 2>&1; then cmd.exe /c start "" "$u" >/dev/null 2>&1 &
  else return 1
  fi
  disown 2>/dev/null || true
  return 0
}
SRC_SEL=()
pick_sources() {
  local cur=0 n=${#SRC_DOM[@]} i line mark note="" cnt
  for ((i = 0; i < n; i++)); do SRC_SEL[i]=$(( i < MAX_SITES ? 1 : 0 )); done   # best ones ticked to start
  printf '\e[?25l\e[?7l'
  LINES_SHOWN=0
  while :; do
    cnt=0; for ((i = 0; i < n; i++)); do (( SRC_SEL[i] )) && cnt=$((cnt + 1)); done
    frame_start
    emit ""
    emit "${BOLD}Sources for \"$QUERY\"${RST} ${DIM}(best speed score first; run test_sites.py to update scores)${RST}"
    if [[ -n $NEWEST ]]; then
      emit "${BOLD}Newest chapter: $(pad_num "$NEWEST")${RST} ${DIM}(on $NEWEST_DOM)${RST}"
    else
      emit "${DIM}Newest chapter: unknown${RST}"
    fi
    emit "${CYN}$cnt of max $MAX_SITES sites ticked to download from${RST}"
    emit ""
    for ((i = 0; i < n; i++)); do
      (( SRC_SEL[i] )) && mark="${GRN}[x]${RST}" || mark="[ ]"
      line=$(printf '%-22s %8s score  %4s chapters  latest %-5s  %s' "${SRC_DOM[i]}" \
             "$([[ ${SRC_SCORE[i]} == 0.00 ]] && echo - || echo "${SRC_SCORE[i]}")" "${SRC_CNT[i]}" \
             "$([[ ${SRC_LATEST[i]} == - ]] && echo '?' || pad_num "${SRC_LATEST[i]}")" \
             "$(fit "${SRC_TITLE[i]}" $((COLS - 78)))")
      if (( i == cur )); then emit " ${REV}>${RST} $mark ${REV}${line}${RST}"; else emit "   $mark $line"; fi
    done
    emit ""
    emit "${DIM}link: $(fit "${SRC_URL[cur]:-(no link)}" $((COLS - 8)))${RST}"
    emit "${YEL}${note}${RST}"
    emit "${DIM}up/down move · space tick/untick · enter continue · 1-$n jump · o open link · q quit${RST}"
    frame_flush
    read_key
    note=""
    case $KEY in
      o|O) if open_url "${SRC_URL[cur]}"; then note="opened ${SRC_DOM[cur]} in your browser"
           else note="can't open a browser from here - copy the link above"; fi ;;
      $'\e[A'|$'\eOA'|k) (( cur > 0 )) && cur=$((cur - 1)) ;;
      $'\e[B'|$'\eOB'|j) (( cur < n - 1 )) && cur=$((cur + 1)) ;;
      [1-9]) (( KEY <= n )) && cur=$((KEY - 1)) ;;
      ' ') if (( SRC_SEL[cur] )); then SRC_SEL[cur]=0
           elif (( cnt >= MAX_SITES )); then note="Max $MAX_SITES sites - untick one first."
           else SRC_SEL[cur]=1; fi ;;
      '') if (( cnt > 0 )); then break; else note="Tick at least one site."; fi ;;
      q|$'\e') frame_erase; printf '\e[?25h\e[?7h'; exit 0 ;;
    esac
  done
  frame_erase
  printf '\e[?25h\e[?7h'
}
pick_sources

PICK_IDX=(); PICK_DOM=()
for ((i = 0; i < ${#SRC_DOM[@]}; i++)); do
  if (( SRC_SEL[i] )); then PICK_IDX+=("$i"); PICK_DOM+=("${SRC_DOM[i]}"); fi
done

# ---- 3b. pick the site the series info (ComicInfo.xml) comes from -------------
# Choices: any of the found sources, MangaDex by name (when it wasn't found), or none.
META_KIND="none"      # src | mangadex | none
META_IDX=-1           # index into SRC_* when META_KIND=src
META_DOM=""
META_NOTE=""          # message shown on the series-info screen (e.g. "no ComicInfo.xml found")
CUSTOM_DIR=""         # folder with existing chapters, when chosen on the series-info screen

# first .cbz/.zip under a folder (2 levels deep, files directly in it first) that holds a ComicInfo.xml
find_folder_template() {
  "$PYTHON" - "$1" <<'PY' 2>/dev/null
import sys, zipfile
from pathlib import Path
root = Path(sys.argv[1])
cands = []
for p in root.rglob("*"):
    try:
        depth = len(p.relative_to(root).parts)
        if depth <= 3 and p.is_file() and p.suffix.lower() in (".cbz", ".zip"):
            cands.append((depth, p.name.lower(), p))
    except Exception:
        pass
for _, _, p in sorted(cands):
    try:
        with zipfile.ZipFile(p) as zf:
            if "ComicInfo.xml" in zf.namelist():
                print(p)
                break
    except Exception:
        pass
PY
}

# list the sub-folders of $dir into names[] / cnts[] (.cbz count of each); used by pick_folder (dynamic scope)
_fp_load() {
  local d f ng=0
  shopt -q nullglob && ng=1
  shopt -s nullglob
  names=(); cnts=()
  for d in "$dir"/*/; do
    d=${d%/}; names+=("${d##*/}")
    f=("$d"/*.cbz); cnts+=("${#f[@]}")
  done
  f=("$dir"/*.cbz); here=${#f[@]}
  (( ng )) || shopt -u nullglob
}

# go to the parent folder, cursor on the one we came from (uses pick_folder's variables)
_fp_up() {
  local i prev
  [[ $dir == / ]] && return
  prev=${dir##*/}; dir="$(dirname -- "$dir")"; _fp_load; cur=0; top=0
  for ((i = 0; i < ${#names[@]}; i++)); do [[ ${names[i]} == "$prev" ]] && { cur=$((i + 1)); break; }; done
}

# interactive folder browser. usage: pick_folder START_DIR -> FOLDER_PICK (return 1 if cancelled)
FOLDER_PICK=""
pick_folder() {
  local dir=$1 cur=0 top=0 view n i p prev note="" here=0 line cnt label
  local -a names=() cnts=()
  [[ -d $dir ]] || dir=$HOME
  dir="$(cd -- "$dir" 2>/dev/null && pwd)" || dir=/
  _fp_load
  printf '\e[?25l\e[?7l'
  LINES_SHOWN=0
  while :; do
    n=$(( ${#names[@]} + 1 ))                      # row 0 is the parent folder
    frame_start
    view=$((ROWS - 9)); (( view < 3 )) && view=3; (( view > n )) && view=n
    (( cur > n - 1 )) && cur=$((n - 1))
    (( cur < top )) && top=$cur
    (( cur >= top + view )) && top=$((cur - view + 1))
    emit ""
    emit "${BOLD}Pick the folder with the existing chapters${RST}"
    fitv "$dir" $((COLS - 24)); emit "${CYN}${FITV}${RST}  ${DIM}($here .cbz here)${RST}"
    emit ""
    for ((i = top; i < top + view; i++)); do
      if (( i == 0 )); then label="../  (parent folder)"; cnt=""
      else
        label="${names[i-1]}/"; cnt=""
        (( cnts[i-1] > 0 )) && cnt="${cnts[i-1]} cbz"
      fi
      fitv "$label" $((COLS - 20)); label=$FITV
      if (( i == cur )); then line=$(printf ' %s>%s %s%-*s%s %s%s%s' "$REV" "$RST" "$REV" $((COLS - 20)) "$label" "$RST" "$DIM" "$cnt" "$RST")
      else line=$(printf '   %-*s %s%s%s' $((COLS - 20)) "$label" "$DIM" "$cnt" "$RST"); fi
      emit "$line"
    done
    (( ${#names[@]} == 0 )) && emit "${DIM}   (no sub-folders)${RST}"
    emit "${DIM}  showing $((top + 1))-$((top + view)) of $n${RST}"
    emit "${YEL}${note}${RST}"
    emit "${DIM}up/down move · enter/right open · left/backspace up · space select highlighted · s select this folder · p type a path · q back${RST}"
    frame_flush
    read_key
    note=""
    case $KEY in
      $'\e[A'|$'\eOA'|k) (( cur > 0 )) && cur=$((cur - 1)) ;;
      $'\e[B'|$'\eOB'|j) (( cur < n - 1 )) && cur=$((cur + 1)) ;;
      $'\e[5~') cur=$((cur - view)); (( cur < 0 )) && cur=0 ;;
      $'\e[6~') cur=$((cur + view)); (( cur > n - 1 )) && cur=$((n - 1)) ;;
      $'\e[H'|$'\e[1~'|g) cur=0 ;;
      $'\e[F'|$'\e[4~'|G) cur=$((n - 1)) ;;
      ''|$'\e[C'|$'\eOC'|l)                           # open the highlighted folder (or go up)
        if (( cur == 0 )); then _fp_up
        elif [[ -r ${dir%/}/${names[cur-1]} ]]; then
          dir="${dir%/}/${names[cur-1]}"; _fp_load; cur=0; top=0
        else note="Can't open that folder."; fi ;;
      $'\e[D'|$'\eOD'|h|$'\x7f'|$'\b') _fp_up ;;     # parent folder, cursor on the one we came from
      ' ') if (( cur == 0 )); then note="Move onto a folder first (or press s to pick the folder you are in)."
           else FOLDER_PICK="${dir%/}/${names[cur-1]}"; break; fi ;;
      s|S) FOLDER_PICK="$dir"; break ;;
      p|P) frame_erase; printf '\e[?25h\e[?7h'
           read -e -r -i "${dir%/}/" -p "${BOLD}Path:${RST} " p || p=""
           printf '\e[?25l\e[?7l'; LINES_SHOWN=0
           p="${p#"${p%%[![:space:]]*}"}"; p="${p%"${p##*[![:space:]]}"}"
           p="${p#\'}"; p="${p%\'}"; p="${p#\"}"; p="${p%\"}"
           p="${p/#\~/$HOME}"
           if [[ -z $p ]]; then :
           elif [[ -d $p ]]; then dir="$(cd -- "$p" && pwd)"; _fp_load; cur=0; top=0
           else note="Not a folder: $p"; fi ;;
      q|Q|$'\e') frame_erase; printf '\e[?25h\e[?7h'; return 1 ;;
    esac
  done
  frame_erase
  printf '\e[?25h\e[?7h'
  return 0
}

# browse for the folder; on success sets CUSTOM_DIR + TEMPLATE and returns 0.
# Otherwise sets META_NOTE and returns 1, so the series-info question is asked again.
ask_meta_folder() {
  local found start=$STUMP_DIR
  [[ -d $start ]] || start=$HOME
  if ! pick_folder "$start"; then META_NOTE="No folder chosen."; return 1; fi
  found="$(find_folder_template "$FOLDER_PICK")"
  if [[ -z $found ]]; then
    META_NOTE="No ComicInfo.xml found in the .cbz files under $FOLDER_PICK - choose the series info again."
    return 1
  fi
  CUSTOM_DIR="$(dirname -- "$found")"
  TEMPLATE="$found"
  return 0
}

pick_meta_site() {
  local cur=0 i n line tag note="$META_NOTE" cnt
  local -a lab=() kind=() idx=()
  META_NOTE=""
  for ((i = 0; i < ${#SRC_DOM[@]}; i++)); do
    tag=""; (( SRC_SEL[i] )) && tag=" (downloading)"
    lab+=("${SRC_DOM[i]}${tag}"); kind+=(src); idx+=("$i")
  done
  if [[ " ${SRC_DOM[*]} " != *" mangadex.org "* ]]; then
    lab+=("mangadex.org (search by name)"); kind+=(mangadex); idx+=(-1)
  fi
  lab+=("custom folder - clone ComicInfo.xml from existing files"); kind+=(folder); idx+=(-1)
  lab+=("none - no ComicInfo.xml"); kind+=(none); idx+=(-1)
  n=${#lab[@]}
  cur=${PICK_IDX[0]}                       # default: the best site you ticked
  printf '\e[?25l\e[?7l'
  LINES_SHOWN=0
  while :; do
    frame_start
    emit ""
    emit "${BOLD}Where should the series info come from?${RST} ${DIM}(genres, summary, series name for ComicInfo.xml)${RST}"
    emit ""
    for ((i = 0; i < n; i++)); do
      line=$(printf '%d) %s' "$((i + 1))" "${lab[i]}")
      if [[ ${kind[i]} == src ]]; then
        line+="   $(fit "${SRC_TITLE[idx[i]]}" $((COLS - 50)))"
      fi
      if (( i == cur )); then emit " ${REV}> ${line} ${RST}"; else emit "   ${line}"; fi
    done
    emit ""
    emit "${YEL}${note}${RST}"
    emit "${DIM}up/down move · enter select · 1-$n jump · o open link · q quit${RST}"
    frame_flush
    read_key
    note=""
    case $KEY in
      o|O) if [[ ${kind[cur]} == src ]] && open_url "${SRC_URL[idx[cur]]}"; then note="opened in your browser"
           else note="no link to open here"; fi ;;
      $'\e[A'|$'\eOA'|k) (( cur > 0 )) && cur=$((cur - 1)) ;;
      $'\e[B'|$'\eOB'|j) (( cur < n - 1 )) && cur=$((cur + 1)) ;;
      [1-9]) (( KEY <= n )) && { cur=$((KEY - 1)); break; } ;;
      '') break ;;
      q|$'\e') frame_erase; printf '\e[?25h\e[?7h'; exit 0 ;;
    esac
  done
  META_KIND=${kind[cur]}; META_IDX=${idx[cur]}
  frame_erase
  printf '\e[?25h\e[?7h'
}
# If the series is already in the Stump library, its first chapter's ComicInfo.xml is cloned into every new
# chapter (only <Number> and "source: <site>" change), so there is nothing to ask or fetch.
TEMPLATE=""
if [[ $COMICINFO != 0 && -d $STUMP_DIR && -f stump_sync.py ]]; then
  TEMPLATE="$("$PYTHON" stump_sync.py template "$STUMP_DIR" "${SRC_TITLE[PICK_IDX[0]]}" "$QUERY" 2>/dev/null </dev/null)"
fi
if [[ -n $TEMPLATE ]]; then
  echo "${DIM}Series already in the library: ComicInfo.xml will be cloned from $(basename -- "$TEMPLATE").${RST}"
elif [[ $COMICINFO != 0 && -f manga_metadata.py ]]; then
  while :; do
    pick_meta_site
    [[ $META_KIND == folder ]] || break
    ask_meta_folder && break          # nothing usable in that folder: ask again
  done
  if [[ -n $CUSTOM_DIR ]]; then
    META_KIND="none"                  # nothing to fetch, the ComicInfo.xml is cloned
    echo "${DIM}ComicInfo.xml will be cloned from $(basename -- "$TEMPLATE") in $CUSTOM_DIR.${RST}"
  else
    case $META_KIND in
      src)      META_DOM="${SRC_DOM[META_IDX]}" ;;
      mangadex) META_DOM="mangadex.org" ;;
    esac
  fi
fi

# series title: from the series-info site if it is one of the found sources, else the best site you ticked
if [[ $META_KIND == src ]]; then SERIES_TITLE="${SRC_TITLE[META_IDX]}"
else SERIES_TITLE="${SRC_TITLE[PICK_IDX[0]]}"; fi
SITES_LABEL="$(IFS=,; echo "${PICK_DOM[*]}")"

# chapters of the chosen sites: one row per chapter number, ascending, with every ticked site that has it
CH_NUM=(); CH_DOMS=(); CH_SHORT=(); declare -A CH_URL=()
while IFS=$'\t' read -r num rest; do
  i=${#CH_NUM[@]}
  CH_NUM+=("$num")
  IFS=$'\t' read -ra _p <<< "$rest"
  doms=""; short=""
  for ((j = 0; j + 1 < ${#_p[@]}; j += 2)); do
    CH_URL["$i|${_p[j]}"]="${_p[j+1]}"
    doms+="${_p[j]} "; short+="${_p[j]%%.*} "
  done
  CH_DOMS+=("${doms% }"); CH_SHORT+=("${short% }")
done < <("$PYTHON" - "$JSON" "${PICK_DOM[@]}" <<'PY'
import json, sys
def key(n):
    try:
        return float(n)
    except ValueError:
        return 1e9
by = {r["domain"]: r for r in json.load(open(sys.argv[1], encoding="utf-8"))}
rows = {}
for d in sys.argv[2:]:                      # ticked sites, best first
    r = by.get(d)
    if not r or not r.get("series"):
        continue
    seen = set()
    for c in sorted(r["series"][0]["chapters"], key=lambda c: key(c["number"])):
        if c["number"] in seen:
            continue
        seen.add(c["number"])
        rows.setdefault(c["number"], {})[d] = c["url"].replace("\t", "")
for num in sorted(rows, key=key):
    print(num + "".join(f"\t{d}\t{u}" for d, u in rows[num].items()))
PY
)
TOTAL=${#CH_NUM[@]}
(( TOTAL > 0 )) || { echo "${RED}No chapters found on the chosen sites.${RST}" >&2; exit 1; }

# ---- 4. pick chapters --------------------------------------------------------
SEL=()
# "Custom" row / c key: type chapters like  1-3,5,6,7-10  (or "all"). Replaces the current ticks.
# A range takes every chapter numbered inside it (7-10 also takes 7.5); a single number takes that chapter.
RANGE_MSG=""
apply_range_input() {
  local spec k v i n=0 t
  local -a pick=() bad=() miss=()
  RANGE_MSG=""
  frame_erase; printf '\e[?25h\e[?7h'
  read -e -r -p "Chapters (e.g. 1-3,5,6,7-10 | all | blank = cancel): " spec || spec=""
  printf '\e[?25l\e[?7l'; LINES_SHOWN=0
  spec="${spec#"${spec%%[![:space:]]*}"}"; spec="${spec%"${spec##*[![:space:]]}"}"
  [[ -n $spec ]] || return 0
  if [[ ${spec,,} == all ]]; then
    for ((i = 0; i < TOTAL; i++)); do SEL[i]=1; done
    RANGE_MSG="All $TOTAL chapters ticked."; return 0
  fi
  for ((i = 0; i < TOTAL; i++)); do pick[i]=0; done
  while read -r k v; do
    case $k in
      I) pick[v]=1 ;;
      E) bad+=("$v") ;;
      M) miss+=("$v") ;;
    esac
  done < <(printf '%s\n' "${CH_NUM[@]}" | awk -v spec="$spec" '
    function isnum(x) { return x ~ /^[0-9]+(\.[0-9]+)?$/ }
    BEGIN { gsub(/[[:space:]]/, "", spec); nt = split(spec, tok, /[,;]/) }
    { num[NR - 1] = isnum($1) ? $1 + 0 : -1; N = NR }
    END {
      for (k = 1; k <= nt; k++) {
        t = tok[k]; if (t == "") continue
        if (isnum(t)) { lo = hi = t + 0 }
        else if (split(t, r, "-") == 2 && isnum(r[1]) && isnum(r[2])) {
          lo = r[1] + 0; hi = r[2] + 0
          if (lo > hi) { x = lo; lo = hi; hi = x }
        } else { print "E " t; continue }
        c = 0
        for (i = 0; i < N; i++) if (num[i] >= lo && num[i] <= hi) { print "I " i; c++ }
        if (!c) print "M " t
      }
    }')
  if (( ${#bad[@]} )); then
    RANGE_MSG="Can't read: ${bad[*]}  (use e.g. 1-3,5,6,7-10) - selection unchanged."; return 0
  fi
  for ((i = 0; i < TOTAL; i++)); do (( pick[i] )) && n=$((n + 1)); done
  if (( n == 0 )); then
    RANGE_MSG="No chapters match: ${miss[*]} - selection unchanged."; return 0
  fi
  for ((i = 0; i < TOTAL; i++)); do SEL[i]=${pick[i]}; done
  RANGE_MSG="Ticked $n chapter(s)."
  (( ${#miss[@]} )) && RANGE_MSG+="  Not found: ${miss[*]}"
  return 0
}

pick_chapters() {
  local cur=0 top=0 view i mark msg="" cnt
  for ((i = 0; i < TOTAL; i++)); do SEL[i]=1; done      # everything ticked: Enter = download all
  printf '\e[?25l\e[?7l'
  LINES_SHOWN=0
  while :; do
    if ! read -t 0; then        # keys still queued (a held arrow): handle them first, draw once at the end
      frame_start
      view=$((ROWS - 10)); (( view < 3 )) && view=3; (( view > TOTAL )) && view=TOTAL
      (( cur >= 0 && cur < top )) && top=$cur
      (( cur >= top + view )) && top=$((cur - view + 1))
      cnt=0; for ((i = 0; i < TOTAL; i++)); do (( SEL[i] )) && cnt=$((cnt + 1)); done
      emit ""
      fitv "$SERIES_TITLE" $((COLS - 20)); emit "${BOLD}${FITV}${RST}"
      fitv "$SITES_LABEL" $((COLS - 40)); emit "${CYN}$cnt of $TOTAL chapters selected${RST} ${DIM}from ${FITV}${RST}"
      emit ""
      if (( cur == -1 )); then emit " ${REV}>${RST} ${REV}Custom: type chapters (e.g. 1-3,5,6,7-10) - press enter${RST}"
      else emit "   ${CYN}Custom: type chapters (e.g. 1-3,5,6,7-10)${RST}"; fi
      for ((i = top; i < top + view; i++)); do
        (( SEL[i] )) && mark="${GRN}[x]${RST}" || mark="[ ]"
        padv "${CH_NUM[i]}"; fitv "${CH_SHORT[i]}" $((COLS - 24))
        if (( i == cur )); then emit " ${REV}>${RST} $mark ${REV}Chapter ${PADV}${RST}  ${DIM}${FITV}${RST}"
        else emit "   $mark Chapter ${PADV}  ${DIM}${FITV}${RST}"; fi
      done
      emit "${DIM}  showing $((top + 1))-$((top + view)) of $TOTAL${RST}"
      emit "${DIM}up/down move · space tick/untick · a all/none · c custom range · enter download · q quit${RST}"
      emit "${YEL}${msg}${RST}"
      frame_flush
    fi
    msg=""
    read_key
    case $KEY in
      $'\e[A'|$'\eOA'|k) (( cur > -1 )) && cur=$((cur - 1)) ;;
      $'\e[B'|$'\eOB'|j) (( cur < TOTAL - 1 )) && cur=$((cur + 1)) ;;
      $'\e[5~') cur=$((cur - view)); (( cur < 0 )) && cur=0 ;;
      $'\e[6~') cur=$((cur + view)); (( cur > TOTAL - 1 )) && cur=$((TOTAL - 1)) ;;
      $'\e[H'|$'\e[1~'|g) cur=0 ;;
      $'\e[F'|$'\e[4~'|G) cur=$((TOTAL - 1)) ;;
      c|C) apply_range_input; msg=$RANGE_MSG ;;
      ' ') if (( cur < 0 )); then apply_range_input; msg=$RANGE_MSG
           else SEL[cur]=$(( 1 - SEL[cur] ))
                (( cur < TOTAL - 1 )) && cur=$((cur + 1)); fi ;;
      a|A) cnt=0; for ((i = 0; i < TOTAL; i++)); do (( SEL[i] )) && cnt=$((cnt + 1)); done
           if (( cnt == TOTAL )); then for ((i = 0; i < TOTAL; i++)); do SEL[i]=0; done
           else for ((i = 0; i < TOTAL; i++)); do SEL[i]=1; done; fi ;;
      '') if (( cur < 0 )); then apply_range_input; msg=$RANGE_MSG
          else
            cnt=0; for ((i = 0; i < TOTAL; i++)); do (( SEL[i] )) && cnt=$((cnt + 1)); done
            if (( cnt > 0 )); then break; else msg="Nothing selected - tick at least one chapter."; fi
          fi ;;
      q|$'\e') frame_erase; printf '\e[?25h\e[?7h'; exit 0 ;;
    esac
    if (( cur < 0 )) && [[ $RANGE_MSG == Ticked* || $RANGE_MSG == All* ]]; then   # after typing a range, jump to the first ticked chapter
      for ((i = 0; i < TOTAL; i++)); do (( SEL[i] )) && { cur=$i; break; }; done
      RANGE_MSG=""
    fi
  done
  frame_erase
  printf '\e[?25h\e[?7h'
}
pick_chapters

# ---- 4b. series info for ComicInfo.xml ---------------------------------------
# Read from the site you picked on the "series info" screen. If that gives nothing, MangaDex is asked by
# name as a fallback. If nothing is found the chapters are still downloaded, just without ComicInfo.xml.
META_FILE=""
if [[ $COMICINFO != 0 && $META_KIND != none ]]; then
  echo "${DIM}Fetching series info (genres, summary) from $META_DOM...${RST}"
  METAJSON="$(mktemp "${TMPDIR:-/tmp}/mangacli.XXXXXX.json")"
  META_SRC=""
  read_meta_site() {
    "$PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1])).get("merged", {}).get("site", ""))' \
      "$METAJSON" 2>/dev/null
  }
  if [[ $META_KIND == src && -n ${SRC_URL[META_IDX]} ]]; then
    # shellcheck disable=SC2086
    "$PYTHON" manga_metadata.py "$QUERY" --url "${SRC_URL[META_IDX]}" \
      $META_ARGS --json "$METAJSON" >/dev/null 2>&1 </dev/null
    META_SRC="$(read_meta_site)"
  elif [[ $META_KIND == mangadex ]]; then
    # shellcheck disable=SC2086
    "$PYTHON" manga_metadata.py "$QUERY" --sites mangadex --stop-after 1 \
      $META_ARGS --json "$METAJSON" >/dev/null 2>&1 </dev/null
    META_SRC="$(read_meta_site)"
  fi
  if [[ -z $META_SRC && $META_DOM != mangadex.org ]]; then
    echo "${DIM}$META_DOM gave no series info, trying MangaDex...${RST}"
    # shellcheck disable=SC2086
    "$PYTHON" manga_metadata.py "$QUERY" --sites mangadex --stop-after 1 \
      $META_ARGS --json "$METAJSON" >/dev/null 2>&1 </dev/null
    META_SRC="$(read_meta_site)"
  fi
  if [[ -n $META_SRC ]]; then
    META_FILE="$METAJSON"
    echo "${DIM}Series info from $META_SRC; ComicInfo.xml will be added to each .cbz.${RST}"
  else
    echo "${YEL}No series info found: the .cbz files get no ComicInfo.xml.${RST}"
  fi
fi

# ---- 4c. Stump destination ---------------------------------------------------
# Chapters are moved to STUMP_DIR/<series>/Chapter NNN.cbz as they finish. If STUMP_DIR isn't there
# (script running on another machine), they stay in DL_DIR and the Stump step is skipped.
DEST_DIR=""
SEEN_STRIP=0; SEEN_PAGED=0     # set from the "format:" line manga_dl.py prints per chapter
# STUMP_DIR itself (.../Books/Manga) is created when its parent exists; if the parent is missing too
# (drive not mounted / another machine) the Stump step is skipped.
[[ -d $STUMP_DIR ]] || { [[ -d "$(dirname "$STUMP_DIR")" ]] && mkdir -p "$STUMP_DIR"; }
if [[ -n $CUSTOM_DIR ]]; then
  DEST_DIR="$CUSTOM_DIR"                          # the folder you pointed at: new chapters go next to the old ones
  FOLDER="$(basename -- "$DEST_DIR")"
  echo "${DIM}Chapters will be saved to $DEST_DIR${RST}"
elif [[ -d $STUMP_DIR ]]; then
  if [[ ! -f stump_sync.py ]]; then
    echo "${YEL}stump_sync.py not found next to mangacli.sh: files stay in $DL_DIR.${RST}"
  elif [[ -n $TEMPLATE ]]; then
    DEST_DIR="$(dirname -- "$TEMPLATE")"          # the existing series folder
    FOLDER="$(basename -- "$DEST_DIR")"
    echo "${DIM}Chapters will be saved to $DEST_DIR${RST}"
  else
    FOLDER="$("$PYTHON" stump_sync.py folder "$STUMP_DIR" "$SERIES_TITLE" ${META_FILE:+--info "$META_FILE"})"
    if [[ -n $FOLDER ]] && mkdir -p "$STUMP_DIR/$FOLDER"; then
      DEST_DIR="$STUMP_DIR/$FOLDER"
      echo "${DIM}Chapters will be saved to $DEST_DIR${RST}"
    else
      echo "${YEL}Couldn't create $STUMP_DIR/$FOLDER: files stay in $DL_DIR.${RST}"
    fi
  fi
else
  echo "${DIM}$STUMP_DIR not found: files stay in $DL_DIR, no Stump step.${RST}"
fi

# ---- 5. plan: shared chapter board, sites claim chapters as they get free ------
# Each site gets JOBS parallel workers (1 if it needs a shared browser profile). Chapters are claimed
# dynamically (see claim_for), not split up front.
[[ $JOBS =~ ^[1-9][0-9]*$ ]] || JOBS=3
declare -A SITE_JOBS=() SITE_PROF=() SITE_RUN=() SITE_DONE=() PROF_RUN=()
ARGS_PROFILE=0; [[ $DL_ARGS == *--profile* ]] && ARGS_PROFILE=1
for d in "${PICK_DOM[@]}"; do
  prof=""
  if (( ARGS_PROFILE )); then
    prof="__args__"        # --profile in DL_ARGS: every job would share that one profile
  else
    prof="$("$PYTHON" -c "import sys; from manga_dl import SITES; print(SITES.get(sys.argv[1], {}).get('default_profile') or '')" \
            "$d" 2>/dev/null </dev/null)"
  fi
  SITE_PROF[$d]=$prof
  if [[ -n $prof ]]; then
    SITE_JOBS[$d]=1
    echo "${DIM}$d uses a shared browser profile, so its chapters download one at a time.${RST}"
  else
    SITE_JOBS[$d]=$JOBS
  fi
  SITE_RUN[$d]=0; SITE_DONE[$d]=0
done

# The shared "board": one entry per wanted chapter. Nothing is assigned up front: whenever a site has a free
# worker it claims the next unclaimed chapter it can get (see claim_for), so faster sites naturally take more.
DL_NUM=(); DL_DOM=(); DL_URL=(); DL_CH=(); DL_TRIED=(); DL_NDOM=()
for ((i = 0; i < TOTAL; i++)); do
  (( SEL[i] )) || continue
  _d=(${CH_DOMS[i]})
  DL_NUM+=("${CH_NUM[i]}"); DL_DOM+=(""); DL_URL+=(""); DL_CH+=("$i"); DL_TRIED+=(""); DL_NDOM+=("${#_d[@]}")
done
N=${#DL_NUM[@]}

NS=${#PICK_DOM[@]}
MAXPAR=0; for d in "${PICK_DOM[@]}"; do MAXPAR=$((MAXPAR + SITE_JOBS[$d])); done
echo "${DIM}Downloading $N chapter(s) from $NS site(s), up to $MAXPAR at once.${RST}"

# ---- 5a. download with live progress -----------------------------------------
mkdir -p "$DL_DIR"
LOG="$DL_DIR/mangacli.log"
: > "$LOG"
ST=(); for ((i = 0; i < N; i++)); do ST[i]=waiting; done
SPIN=('|' '/' '-' '\'); FR=0; CUR=0

render_progress() {
  local i d view start end done_n=0 fail_n=0 label first="" act
  for ((i = 0; i < N; i++)); do
    [[ ${ST[i]} == done ]] && done_n=$((done_n + 1))
    [[ ${ST[i]} == failed ]] && fail_n=$((fail_n + 1))
    [[ -z $first && ${ST[i]} != done && ${ST[i]} != failed ]] && first=$i
  done
  CUR=${first:-$((N - 1))}
  view=$((ROWS - 8 - NS)); (( view < 3 )) && view=3; (( view > N )) && view=N
  start=$((CUR - view / 3)); (( start < 0 )) && start=0
  (( start + view > N )) && start=$((N - view))
  end=$((start + view))
  frame_start
  emit ""
  local suffix="  ($SITES_LABEL -> $DL_DIR)" avail=$((COLS - 15))
  if (( avail - ${#suffix} >= 12 )); then
    emit "${BOLD}Series title: $(fit "$SERIES_TITLE" $((avail - ${#suffix})))${RST}${DIM}${suffix}${RST}"
  else
    emit "${BOLD}Series title: $(fit "$SERIES_TITLE" $avail)${RST}"
  fi
  for d in "${PICK_DOM[@]}"; do
    act=${SITE_RUN[$d]}
    emit "${DIM}  $(printf '%-24s' "$d") ${SITE_DONE[$d]} done · ${RST}${YEL}${act} active${RST}"
  done
  emit ""
  for ((i = start; i < end; i++)); do
    label="Chapter $(pad_num "${DL_NUM[i]}")"
    case ${ST[i]} in
      done)        emit "  $label - ${GRN}Downloaded${RST} ${DIM}${DL_DOM[i]%%.*}${RST}" ;;
      downloading) emit "  $label - ${YEL}Downloading ${SPIN[FR % 4]}${RST} ${DIM}${DL_DOM[i]%%.*}${RST}" ;;
      failed)      emit "  $label - ${RED}Failed${RST} ${DIM}${DL_DOM[i]%%.*}${RST}" ;;
      *)           emit "  ${DIM}$label - Waiting ${DL_DOM[i]%%.*}${RST}" ;;
    esac
  done
  (( view < N )) && emit "${DIM}  showing $((start + 1))-$end of $N${RST}" || emit ""
  emit "${CYN}Downloaded $done_n/$N${RST}$( (( fail_n )) && printf '  %sFailed %d%s' "$RED" "$fail_n" "$RST")"
  frame_flush
}

LOGTMP="$(mktemp -d "${TMPDIR:-/tmp}/mangacli.XXXXXX")"

start_job() {
  local i=$1 info=() d=${DL_DOM[$1]} p
  ST[i]=downloading
  SITE_RUN[$d]=$(( ${SITE_RUN[$d]} + 1 ))
  p=${SITE_PROF[$d]}
  [[ -n $p ]] && PROF_RUN[$p]=$(( ${PROF_RUN[$p]:-0} + 1 ))
  DL_TRIED[i]+=" $d"
  if [[ -n $TEMPLATE ]]; then info=(--clone-from "$TEMPLATE" --number "${DL_NUM[i]}")
  elif [[ -n $META_FILE ]]; then info=(--series-info "$META_FILE" --number "${DL_NUM[i]}"); fi
  # shellcheck disable=SC2086
  "$PYTHON" manga_dl.py "${DL_URL[i]}" -o "$DL_DIR" "${info[@]}" $DL_ARGS </dev/null >"$LOGTMP/$i.log" 2>&1 &
  PID[i]=$!
}
finish_job() {
  local i=$1 cbz dest d=${DL_DOM[$1]} p
  if wait "${PID[i]}"; then ST[i]=done; else ST[i]=failed; fi
  SITE_RUN[$d]=$(( ${SITE_RUN[$d]} - 1 ))
  p=${SITE_PROF[$d]}
  [[ -n $p ]] && PROF_RUN[$p]=$(( ${PROF_RUN[$p]:-1} - 1 ))
  if [[ ${ST[i]} == done && -n $DEST_DIR ]]; then
    # manga_dl.py prints "N pages -> path/to/Chapter 001.cbz"; move that file, keeping its name, into the series folder
    cbz="$(sed -n 's/^[0-9]* pages -> //p' "$LOGTMP/$i.log" | tail -n 1)"
    dest="$DEST_DIR/$(basename -- "$cbz")"
    if [[ -f $cbz ]] && mv -f -- "$cbz" "$dest"; then
      echo "moved to $dest" >> "$LOGTMP/$i.log"; MOVED=$((MOVED + 1))
    else
      echo "could not move '$cbz' to '$dest'" >> "$LOGTMP/$i.log"; ST[i]=failed
    fi
  fi
  [[ ${ST[i]} == done ]] && SITE_DONE[$d]=$(( ${SITE_DONE[$d]} + 1 ))
  # page shapes beat genres: a tall-page chapter means long strip, whatever the site calls it
  case "$(sed -n 's/^format: \([a-z-]*\).*/\1/p' "$LOGTMP/$i.log" | tail -n 1)" in
    long-strip) SEEN_STRIP=1 ;;
    paged)      SEEN_PAGED=1 ;;
  esac
  { printf '\n=== Chapter %s  %s  %s  [%s]\n' "${DL_NUM[i]}" "$d" "${DL_URL[i]}" "${ST[i]}"
    cat "$LOGTMP/$i.log"; } >> "$LOG"
  PID[i]=""
}

# claim_for SITE -> sets CLAIM to the next waiting chapter SITE can download (empty if none).
# Pass 1 takes chapters only this site has (nobody else can do them); pass 2 takes any chapter in order.
# A site never claims a chapter it already failed on.
LOW=0; CLAIM=""
claim_for() {
  local d=$1 pass i
  CLAIM=""
  while (( LOW < N )) && [[ ${ST[LOW]} == done || ${ST[LOW]} == failed ]]; do LOW=$((LOW + 1)); done
  for pass in 1 2; do
    for ((i = LOW; i < N; i++)); do
      [[ ${ST[i]} == waiting ]] || continue
      (( pass == 1 && DL_NDOM[i] > 1 )) && continue
      [[ " ${CH_DOMS[DL_CH[i]]} " == *" $d "* ]] || continue
      [[ " ${DL_TRIED[i]} " == *" $d "* ]] && continue
      CLAIM=$i; return
    done
  done
}
untried_site() {   # does any ticked site that has chapter $1 still not have tried it?
  local i=$1 d
  for d in ${CH_DOMS[DL_CH[i]]}; do
    [[ " ${DL_TRIED[i]} " == *" $d "* ]] || return 0
  done
  return 1
}

printf '\e[?25l\e[?7l'
LINES_SHOWN=0
ACTIVE=(); finished=0
while (( finished < N )); do
  # top up every site's own pool of workers: each free worker claims the next chapter it can get
  for d in "${PICK_DOM[@]}"; do
    while (( ${SITE_RUN[$d]} < ${SITE_JOBS[$d]} )); do
      p=${SITE_PROF[$d]}
      [[ -n $p && ${PROF_RUN[$p]:-0} -gt 0 ]] && break      # that browser profile is busy
      claim_for "$d"
      [[ -n $CLAIM ]] || break                               # nothing left this site can take
      i=$CLAIM
      DL_DOM[i]=$d; DL_URL[i]=${CH_URL["${DL_CH[i]}|$d"]}
      start_job "$i"; ACTIVE+=("$i")
    done
  done
  # collect the ones that ended; a failed chapter goes back on the board for a site that hasn't tried it
  STILL=()
  for i in "${ACTIVE[@]}"; do
    if kill -0 "${PID[i]}" 2>/dev/null; then STILL+=("$i")
    else
      finish_job "$i"
      if [[ ${ST[i]} == failed ]] && untried_site "$i"; then ST[i]=waiting
      else finished=$((finished + 1)); fi
    fi
  done
  ACTIVE=("${STILL[@]}")
  render_progress
  FR=$((FR + 1))
  sleep 0.15
done
printf '\e[?25h\e[?7h'

# ---- 5b. second chances for failed chapters ----------------------------------
# "No pages found" after a burst of quick downloads is usually the site throttling us. Wait, then retry
# the failures one at a time, each on a site that has not been tried for it yet (if more than one ticked
# site has that chapter). Successful retries are moved into the library like the rest, so the
# permissions / Stump / Discord steps below see them. RETRIES=0 turns this off.
reassign() {
  local i=$1 c=${DL_CH[$1]} d alt=""
  for d in ${CH_DOMS[c]}; do
    [[ " ${DL_TRIED[i]} " == *" $d "* ]] || { alt=$d; break; }
  done
  if [[ -z $alt ]]; then DL_TRIED[i]=""; alt=${DL_DOM[i]}; fi     # every site tried: start over where it was
  DL_DOM[i]=$alt; DL_URL[i]=${CH_URL["$c|$alt"]}
}
for ((round = 1; round <= RETRIES; round++)); do
  RETRY_IDX=()
  for ((i = 0; i < N; i++)); do [[ ${ST[i]} == failed ]] && RETRY_IDX+=("$i"); done
  (( ${#RETRY_IDX[@]} )) || break
  echo
  echo "${YEL}${#RETRY_IDX[@]} chapter(s) failed. Retry $round/$RETRIES in ${RETRY_WAIT}s, one at a time...${RST}"
  sleep "$RETRY_WAIT"
  for i in "${RETRY_IDX[@]}"; do
    reassign "$i"
    printf '  Chapter %s (%s) ... ' "$(pad_num "${DL_NUM[i]}")" "${DL_DOM[i]}"
    start_job "$i"
    finish_job "$i"
    if [[ ${ST[i]} == done ]]; then echo "${GRN}ok${RST}"; else echo "${RED}failed${RST}"; fi
    sleep 3
  done
done

# ---- 5a. fix file permissions on the library host ----------------------------
# Pings the stump-perms service (stump_perms_server.py on the machine that holds the library) so the new
# files get the owner/permissions Stump needs. Done A failure only prints a warning.
if [[ -n $DEST_DIR && -n $STUMP_PERMS_URL ]] && (( MOVED > 0 )); then
  echo
  "$PYTHON" stump_sync.py perms --url "$STUMP_PERMS_URL" </dev/null \
    || echo "${YEL}Permissions step failed: new files may not be readable by Stump yet.${RST}"
fi

# ---- 5c. Discord notification ------------------------------------------------
# Posts a "Files updated/added" embed (with cover) when DISCORD_WEBHOOK is set in stump.env.
if [[ -n $DEST_DIR && -n ${DISCORD_WEBHOOK:-} ]] && (( MOVED > 0 )); then
  NEW_LABELS=()
  for ((i = 0; i < N; i++)); do
    [[ ${ST[i]} == done ]] && NEW_LABELS+=("Chapter $(pad_num3 "${DL_NUM[i]}")")
  done
  if (( ${#NEW_LABELS[@]} )); then
    "$PYTHON" stump_sync.py notify --title "${FOLDER:-$SERIES_TITLE}" --new "${NEW_LABELS[@]}" </dev/null \
      || echo "${YEL}Discord notification failed.${RST}"
  fi
fi

# ---- 6. summary --------------------------------------------------------------
echo
FAILED=()
for ((i = 0; i < N; i++)); do [[ ${ST[i]} == failed ]] && FAILED+=("${DL_NUM[i]}"); done
if (( ${#FAILED[@]} )); then
  echo "${RED}${#FAILED[@]} chapter(s) failed:${RST} ${FAILED[*]}"
  echo "Details: $LOG"
  exit 1
fi
echo "${GRN}All $N chapter(s) saved to ${DEST_DIR:-$DL_DIR}${RST}"
}; exit $?   # same line on purpose: bash must not read another line from the file afterwards
