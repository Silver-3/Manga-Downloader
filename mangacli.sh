#!/usr/bin/env bash
# mangacli.sh - search a manga, pick a source, pick chapters, download to ./downloads
#
#   ./mangacli.sh
#
# Flow: ask for a name -> manga_search.py finds up to 3 sources (most chapters first)
#       -> pick a source -> tick chapters (all are ticked to start) -> manga_dl.py
#       downloads them one by one into ./downloads with a live progress list.
#
# Keep this file next to manga_dl.py, manga_search.py and supported_sites.json.
#
# Optional environment variables:
#   PYTHON       python to use                      (default: python3)
#   DL_DIR       download folder                    (default: ./downloads)
#   SEARCH_ARGS  extra flags for manga_search.py    e.g. SEARCH_ARGS="--stop-after 0"
#   DL_ARGS      extra flags for manga_dl.py        e.g. DL_ARGS="--profile cf_profile"
#   JOBS         chapters downloaded in parallel    (default: 3)
#   COMICINFO    0 = don't add ComicInfo.xml to the .cbz files   (default: 1)
#   META_ARGS    extra flags for manga_metadata.py  e.g. META_ARGS="--min-score 0.6"
#   RETRIES      how many times failed chapters are retried, one at a time   (default: 2, 0 = off)
#   RETRY_WAIT   seconds to wait before each retry round                     (default: 30)
#   STUMP_DIR    Stump library folder the series folders go into   (default: /mnt/storage/Books/Manga)
#
# ComicInfo.xml (series name, summary, genres) comes from manga_metadata.py:
# the source site you picked first, then MangaDex. Needs manga_metadata.py next to this file.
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
JOBS="${JOBS:-3}"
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

term_size() {
  local r c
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
QUERY="$*"
if [[ -z $QUERY ]]; then
  read -r -p "${BOLD}Manga name:${RST} " QUERY
fi
QUERY="${QUERY#"${QUERY%%[![:space:]]*}"}"; QUERY="${QUERY%"${QUERY##*[![:space:]]}"}"
[[ -n $QUERY ]] || { echo "No name given."; exit 1; }

# ---- 2. search ---------------------------------------------------------------
JSON="$(mktemp "${TMPDIR:-/tmp}/mangacli.XXXXXX.json")"
echo
echo "${DIM}Searching supported sites (stops after 3 sources have it)...${RST}"
# shellcheck disable=SC2086
"$PYTHON" manga_search.py "$QUERY" --stop-after 3 $SEARCH_ARGS --json "$JSON" >/dev/null </dev/null
if [[ ! -s $JSON ]]; then
  echo "${RED}Search failed or found nothing.${RST} Run:  $PYTHON manga_search.py \"$QUERY\"  to see why." >&2
  exit 1
fi

SRC_CNT=(); SRC_DOM=(); SRC_URL=(); SRC_TITLE=()
while IFS=$'\t' read -r cnt dom url title; do
  SRC_CNT+=("$cnt"); SRC_DOM+=("$dom"); SRC_URL+=("$url"); SRC_TITLE+=("$title")
done < <("$PYTHON" - "$JSON" <<'PY'
import json, sys
rows = []
for r in json.load(open(sys.argv[1], encoding="utf-8")):
    if r.get("error") or not r.get("series"):
        continue
    s = r["series"][0]
    if s.get("chapter_count", 0) > 0:
        rows.append((s["chapter_count"], r["domain"], s.get("url", "").replace("\t", ""),
                     s["title"].replace("\t", " ")))
rows.sort(key=lambda x: -x[0])
for c, d, u, t in rows[:3]:
    print(f"{c}\t{d}\t{u}\t{t}")
PY
)

if (( ${#SRC_DOM[@]} == 0 )); then
  echo "${RED}No source with readable chapters for \"$QUERY\".${RST}" >&2
  exit 1
fi

# ---- 3. pick a source --------------------------------------------------------
SRC_PICK=0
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
pick_source() {
  local cur=0 n=${#SRC_DOM[@]} i line note=""
  printf '\e[?25l\e[?7l'
  LINES_SHOWN=0
  while :; do
    frame_start
    emit ""
    emit "${BOLD}Sources for \"$QUERY\"${RST} ${DIM}(most chapters first)${RST}"
    emit ""
    for ((i = 0; i < n; i++)); do
      line=$(printf '%d) %-24s %5s chapters   %s' "$((i + 1))" "${SRC_DOM[i]}" "${SRC_CNT[i]}" \
             "$(fit "${SRC_TITLE[i]}" $((COLS - 52)))")
      if (( i == cur )); then emit " ${REV}> ${line} ${RST}"; else emit "   ${line}"; fi
    done
    emit ""
    emit "${DIM}link: $(fit "${SRC_URL[cur]:-(no link)}" $((COLS - 8)))${RST}"
    emit "${YEL}${note}${RST}"
    emit "${DIM}up/down move · enter select · 1-$n jump · o open link in browser · q quit${RST}"
    frame_flush
    read_key
    note=""
    case $KEY in
      o|O) if open_url "${SRC_URL[cur]}"; then note="opened ${SRC_DOM[cur]} in your browser"
           else note="can't open a browser from here - copy the link above"; fi ;;
      $'\e[A'|$'\eOA'|k) (( cur > 0 )) && cur=$((cur - 1)) ;;
      $'\e[B'|$'\eOB'|j) (( cur < n - 1 )) && cur=$((cur + 1)) ;;
      [1-9]) (( KEY <= n )) && { cur=$((KEY - 1)); break; } ;;
      '') break ;;
      q|$'\e') frame_erase; printf '\e[?25h\e[?7h'; exit 0 ;;
    esac
  done
  SRC_PICK=$cur
  frame_erase
  printf '\e[?25h\e[?7h'
}
pick_source

SERIES_TITLE="${SRC_TITLE[SRC_PICK]}"
SOURCE="${SRC_DOM[SRC_PICK]}"

# chapters of the chosen source, ascending
CH_NUM=(); CH_URL=()
while IFS=$'\t' read -r num url; do
  CH_NUM+=("$num"); CH_URL+=("$url")
done < <("$PYTHON" - "$JSON" "$SOURCE" <<'PY'
import json, sys
def key(c):
    try:
        return float(c["number"])
    except ValueError:
        return 1e9
for r in json.load(open(sys.argv[1], encoding="utf-8")):
    if r["domain"] == sys.argv[2] and r.get("series"):
        seen = set()
        for c in sorted(r["series"][0]["chapters"], key=key):
            if c["number"] in seen:
                continue
            seen.add(c["number"])
            print(f'{c["number"]}\t{c["url"]}')
        break
PY
)
TOTAL=${#CH_NUM[@]}
(( TOTAL > 0 )) || { echo "${RED}No chapters found on $SOURCE.${RST}" >&2; exit 1; }

# ---- 4. pick chapters --------------------------------------------------------
SEL=()
pick_chapters() {
  local cur=0 top=0 view i mark msg="" cnt
  for ((i = 0; i < TOTAL; i++)); do SEL[i]=1; done      # everything ticked: Enter = download all
  printf '\e[?25l\e[?7l'
  LINES_SHOWN=0
  while :; do
    frame_start
    view=$((ROWS - 9)); (( view < 3 )) && view=3; (( view > TOTAL )) && view=TOTAL
    (( cur < top )) && top=$cur
    (( cur >= top + view )) && top=$((cur - view + 1))
    cnt=0; for ((i = 0; i < TOTAL; i++)); do (( SEL[i] )) && cnt=$((cnt + 1)); done
    emit ""
    emit "${BOLD}$(fit "$SERIES_TITLE" $((COLS - 20)))${RST} ${DIM}on $SOURCE${RST}"
    emit "${CYN}$cnt of $TOTAL chapters selected${RST}"
    emit ""
    for ((i = top; i < top + view; i++)); do
      (( SEL[i] )) && mark="${GRN}[x]${RST}" || mark="[ ]"
      if (( i == cur )); then emit " ${REV}>${RST} $mark ${REV}Chapter $(pad_num "${CH_NUM[i]}")${RST}"
      else emit "   $mark Chapter $(pad_num "${CH_NUM[i]}")"; fi
    done
    emit "${DIM}  showing $((top + 1))-$((top + view)) of $TOTAL${RST}"
    emit "${DIM}up/down move · space tick/untick · a all/none · enter download · q quit${RST}"
    emit "${YEL}${msg}${RST}"
    frame_flush
    msg=""
    read_key
    case $KEY in
      $'\e[A'|$'\eOA'|k) (( cur > 0 )) && cur=$((cur - 1)) ;;
      $'\e[B'|$'\eOB'|j) (( cur < TOTAL - 1 )) && cur=$((cur + 1)) ;;
      $'\e[5~') cur=$((cur - view)); (( cur < 0 )) && cur=0 ;;
      $'\e[6~') cur=$((cur + view)); (( cur > TOTAL - 1 )) && cur=$((TOTAL - 1)) ;;
      $'\e[H'|$'\e[1~'|g) cur=0 ;;
      $'\e[F'|$'\e[4~'|G) cur=$((TOTAL - 1)) ;;
      ' ') SEL[cur]=$(( 1 - SEL[cur] ))
           (( cur < TOTAL - 1 )) && cur=$((cur + 1)) ;;
      a|A) if (( cnt == TOTAL )); then for ((i = 0; i < TOTAL; i++)); do SEL[i]=0; done
           else for ((i = 0; i < TOTAL; i++)); do SEL[i]=1; done; fi ;;
      '') if (( cnt > 0 )); then break; else msg="Nothing selected - tick at least one chapter."; fi ;;
      q|$'\e') frame_erase; printf '\e[?25h\e[?7h'; exit 0 ;;
    esac
  done
  frame_erase
  printf '\e[?25h\e[?7h'
}
pick_chapters

# ---- 4b. series info for ComicInfo.xml ---------------------------------------
# The series page of the source you picked (the site the chapters come from) is read first.
# Only if that gives nothing, MangaDex is asked by name as a fallback. If nothing is found the
# chapters are still downloaded, just without ComicInfo.xml.
META_FILE=""
if [[ $COMICINFO != 0 ]]; then
  if [[ ! -f manga_metadata.py ]]; then
    echo "${DIM}manga_metadata.py not found next to mangacli.sh: no ComicInfo.xml will be added.${RST}"
  else
    echo "${DIM}Fetching series info (genres, summary)...${RST}"
    METAJSON="$(mktemp "${TMPDIR:-/tmp}/mangacli.XXXXXX.json")"
    META_SRC=""
    read_meta_site() {
      "$PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1])).get("merged", {}).get("site", ""))' \
        "$METAJSON" 2>/dev/null
    }
    if [[ -n ${SRC_URL[SRC_PICK]} ]]; then
      # same site the chapters come from: read its series page directly
      # shellcheck disable=SC2086
      "$PYTHON" manga_metadata.py "$QUERY" --url "${SRC_URL[SRC_PICK]}" \
        $META_ARGS --json "$METAJSON" >/dev/null 2>&1 </dev/null
      META_SRC="$(read_meta_site)"
    fi
    if [[ -z $META_SRC && $SOURCE != mangadex.org ]]; then
      echo "${DIM}$SOURCE gave no series info, trying MangaDex...${RST}"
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
fi

# ---- 4c. Stump destination ---------------------------------------------------
# Chapters are moved to STUMP_DIR/<series>/Chapter NNN.cbz as they finish. If STUMP_DIR isn't there
# (script running on another machine), they stay in DL_DIR and the Stump step is skipped.
DEST_DIR=""
SEEN_STRIP=0; SEEN_PAGED=0     # set from the "format:" line manga_dl.py prints per chapter
# STUMP_DIR itself (.../Books/Manga) is created when its parent exists; if the parent is missing too
# (drive not mounted / another machine) the Stump step is skipped.
[[ -d $STUMP_DIR ]] || { [[ -d "$(dirname "$STUMP_DIR")" ]] && mkdir -p "$STUMP_DIR"; }
if [[ -d $STUMP_DIR ]]; then
  if [[ ! -f stump_sync.py ]]; then
    echo "${YEL}stump_sync.py not found next to mangacli.sh: files stay in $DL_DIR.${RST}"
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

DL_NUM=(); DL_URL=()
for ((i = 0; i < TOTAL; i++)); do
  if (( SEL[i] )); then DL_NUM+=("${CH_NUM[i]}"); DL_URL+=("${CH_URL[i]}"); fi
done
N=${#DL_NUM[@]}

# ---- 5. download with live progress -----------------------------------------
mkdir -p "$DL_DIR"
LOG="$DL_DIR/mangacli.log"
: > "$LOG"
ST=(); for ((i = 0; i < N; i++)); do ST[i]=waiting; done
SPIN=('|' '/' '-' '\'); FR=0; CUR=0

render_progress() {
  local i view start end done_n=0 fail_n=0 label first=""
  for ((i = 0; i < N; i++)); do
    [[ ${ST[i]} == done ]] && done_n=$((done_n + 1))
    [[ ${ST[i]} == failed ]] && fail_n=$((fail_n + 1))
    [[ -z $first && ${ST[i]} != done && ${ST[i]} != failed ]] && first=$i
  done
  CUR=${first:-$((N - 1))}
  view=$((ROWS - 8)); (( view < 3 )) && view=3; (( view > N )) && view=N
  start=$((CUR - view / 3)); (( start < 0 )) && start=0
  (( start + view > N )) && start=$((N - view))
  end=$((start + view))
  frame_start
  emit ""
  local suffix="  ($SOURCE -> $DL_DIR)" avail=$((COLS - 15))
  if (( avail - ${#suffix} >= 12 )); then
    emit "${BOLD}Series title: $(fit "$SERIES_TITLE" $((avail - ${#suffix})))${RST}${DIM}${suffix}${RST}"
  else
    emit "${BOLD}Series title: $(fit "$SERIES_TITLE" $avail)${RST}"
  fi
  emit ""
  for ((i = start; i < end; i++)); do
    label="Chapter $(pad_num "${DL_NUM[i]}")"
    case ${ST[i]} in
      done)        emit "  $label - ${GRN}Downloaded${RST}" ;;
      downloading) emit "  $label - ${YEL}Downloading ${SPIN[FR % 4]}${RST}" ;;
      failed)      emit "  $label - ${RED}Failed${RST}" ;;
      *)           emit "  ${DIM}$label - Waiting${RST}" ;;
    esac
  done
  (( view < N )) && emit "${DIM}  showing $((start + 1))-$end of $N${RST}" || emit ""
  emit "${CYN}Downloaded $done_n/$N${RST}$( (( fail_n )) && printf '  %sFailed %d%s' "$RED" "$fail_n" "$RST")"
  frame_flush
}

# Parallel workers. Sites that use a shared browser profile (Cloudflare cookies) can't be
# opened by two processes at once, so those run one at a time.
[[ $JOBS =~ ^[1-9][0-9]*$ ]] || JOBS=3
SERIAL=0
[[ $DL_ARGS == *--profile* ]] && SERIAL=1
if (( ! SERIAL )); then
  "$PYTHON" -c "import sys; from manga_dl import SITES; sys.exit(0 if SITES.get(sys.argv[1], {}).get('default_profile') else 1)" \
    "$SOURCE" 2>/dev/null && SERIAL=1
fi
if (( SERIAL && JOBS > 1 )); then
  JOBS=1
  echo "${DIM}$SOURCE uses a shared browser profile, so chapters download one at a time.${RST}"
fi
(( JOBS > N )) && JOBS=$N

LOGTMP="$(mktemp -d "${TMPDIR:-/tmp}/mangacli.XXXXXX")"

start_job() {
  local i=$1 info=()
  ST[i]=downloading
  [[ -n $META_FILE ]] && info=(--series-info "$META_FILE" --number "${DL_NUM[i]}")
  # shellcheck disable=SC2086
  "$PYTHON" manga_dl.py "${DL_URL[i]}" -o "$DL_DIR" "${info[@]}" $DL_ARGS </dev/null >"$LOGTMP/$i.log" 2>&1 &
  PID[i]=$!
}
finish_job() {
  local i=$1 cbz dest
  if wait "${PID[i]}"; then ST[i]=done; else ST[i]=failed; fi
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
  # page shapes beat genres: a tall-page chapter means long strip, whatever the site calls it
  case "$(sed -n 's/^format: \([a-z-]*\).*/\1/p' "$LOGTMP/$i.log" | tail -n 1)" in
    long-strip) SEEN_STRIP=1 ;;
    paged)      SEEN_PAGED=1 ;;
  esac
  { printf '\n=== Chapter %s  %s  [%s]\n' "${DL_NUM[i]}" "${DL_URL[i]}" "${ST[i]}"
    cat "$LOGTMP/$i.log"; } >> "$LOG"
  PID[i]=""
}

printf '\e[?25l\e[?7l'
LINES_SHOWN=0
next=0; running=0; finished=0
while (( finished < N )); do
  while (( running < JOBS && next < N )); do
    start_job "$next"; next=$((next + 1)); running=$((running + 1))
  done
  for ((i = 0; i < N; i++)); do
    if [[ -n ${PID[i]:-} ]] && ! kill -0 "${PID[i]}" 2>/dev/null; then
      finish_job "$i"; running=$((running - 1)); finished=$((finished + 1))
    fi
  done
  render_progress
  FR=$((FR + 1))
  sleep 0.15
done
printf '\e[?25h\e[?7h'

# ---- 5-retry. second chances for failed chapters -----------------------------
# "No pages found" after a burst of quick downloads is usually the site throttling us. Wait, then retry
# the failures one at a time. Successful retries are moved into the library like the rest, so the
# permissions / Stump / Discord steps below see them. RETRIES=0 turns this off.
for ((round = 1; round <= RETRIES; round++)); do
  RETRY_IDX=()
  for ((i = 0; i < N; i++)); do [[ ${ST[i]} == failed ]] && RETRY_IDX+=("$i"); done
  (( ${#RETRY_IDX[@]} )) || break
  echo
  echo "${YEL}${#RETRY_IDX[@]} chapter(s) failed. Retry $round/$RETRIES in ${RETRY_WAIT}s, one at a time...${RST}"
  sleep "$RETRY_WAIT"
  for i in "${RETRY_IDX[@]}"; do
    printf '  Chapter %s ... ' "$(pad_num "${DL_NUM[i]}")"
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
