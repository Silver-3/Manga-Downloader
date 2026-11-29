#!/usr/bin/env python3
"""
cf_pool.py - a small pool of system-Chrome profiles shared by manga_dl.py, manga_search.py and
manga_metadata.py (and so by mangacli.sh, test_sites.py ...).

WHY
    Chrome lets only one browser use a profile folder. Cloudflare sites need the system Chrome
    (the auto-click in manga_dl.wait_for_cloudflare does the rest), so ten parallel downloads
    cannot all use one profile. This pool hands out profile slots instead.

HOW IT WORKS
    profiles/                  next to this script
        profile1/ ... profileN/    one Chrome user-data-dir each (N = POOL_SIZE, default 5)
        .state/                    lock files + profileN.json ({"port", "pid", "xvfb", "headed"} of the
                                   browser running in that slot); never delete while something runs
    - A download / search asks for a lease:   with lease(headed) as L:  ...  L.cdp  (the CDP url)
    - It picks the least-busy slot. An idle slot gets a fresh Chrome (detached, so it outlives the
      process that started it). A slot whose Chrome is already open is SHARED: you just open another
      tab in it (up to TABS_PER_PROFILE users per slot).
    - When every slot is full the caller waits (polling) until a user leaves.
    - The last user to leave a slot closes its Chrome, so nothing is left running.
    - Locks are flock()s, so a crashed process frees its place by itself (no stale lock files).
    - Works across processes (mangacli.sh running up to 9 downloads) and across threads.

SETTINGS (environment variables)
    MANGA_PROFILES=5         number of profile slots
    MANGA_TABS=3             users (tabs) allowed per open profile
    MANGA_BROWSER=/path      browser binary (default: chromium / google-chrome / brave on PATH)
    MANGA_BROWSER_ARGS=...   extra browser flags, e.g. --no-sandbox inside a container
Linux / macOS only (uses fcntl).
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROFILES_DIR = HERE / "profiles"
STATE_DIR = PROFILES_DIR / ".state"      # lock files + the running browser's port (safe to delete when nothing runs)
POOL_SIZE = max(1, int(os.environ.get("MANGA_PROFILES", "5") or 5))
TABS_PER_PROFILE = max(1, int(os.environ.get("MANGA_TABS", "3") or 3))
WAIT_LIMIT = 900            # seconds a caller waits for a free slot before giving up
UA_HEADLESS_FIX = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
# Tabs that are not in front would otherwise get throttled (timers, lazy loading, scroll readers)
BROWSER_FLAGS = ["--no-first-run", "--no-default-browser-check", "--disable-background-networking",
                 "--disable-background-timer-throttling", "--disable-backgrounding-occluded-windows",
                 "--disable-renderer-backgrounding", "--disable-features=CalculateNativeWinOcclusion"]

_thread_lock = threading.Lock()      # flock is per open-file, but keep threads of one process orderly


def _find_browser() -> str | None:
    path = os.environ.get("MANGA_BROWSER")
    for c in ([path] if path else []) + ["chromium", "google-chrome-stable", "google-chrome",
                                        "chrome", "brave", "brave-browser", "chromium-browser"]:
        if c and (shutil.which(c) or Path(c).is_file()):
            return shutil.which(c) or c
    return None


def _port_alive(port: int) -> bool:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1).read()
        return True
    except Exception:
        return False


def _kill(pid: int | None, sig=signal.SIGTERM) -> None:
    if pid:
        try:
            os.kill(int(pid), sig)
        except Exception:
            pass


class _Flock:
    """An flock()ed file; released by close() or when the process dies."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)

    def try_lock(self) -> bool:
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def lock(self) -> None:
        fcntl.flock(self.fd, fcntl.LOCK_EX)

    def unlock(self) -> None:
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        except OSError:
            pass

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass


class _Slot:
    def __init__(self, n: int):
        self.n = n
        self.dir = PROFILES_DIR / f"profile{n}"
        self.info_file = STATE_DIR / f"profile{n}.json"
        self.gate_path = STATE_DIR / f"profile{n}.lock"             # held briefly: join / leave / launch

    def token_path(self, k: int) -> Path:
        return STATE_DIR / f"profile{self.n}.user{k}.lock"         # one per tab; held for the whole use

    def info(self) -> dict | None:
        try:
            d = json.loads(self.info_file.read_text(encoding="utf-8"))
            return d if _port_alive(int(d["port"])) else None
        except Exception:
            return None

    def users(self) -> int:
        """How many tokens are held right now (probe: try to take each one, give it straight back)."""
        n = 0
        for k in range(TABS_PER_PROFILE):
            f = _Flock(self.token_path(k))
            try:
                if f.try_lock():
                    f.unlock()
                else:
                    n += 1
            finally:
                f.close()
        return n


def _launch(slot: _Slot, headed: bool) -> dict:
    """Start Chrome on this slot's profile, detached from this process. Caller holds the slot gate."""
    exe = _find_browser()
    if not exe:
        raise RuntimeError("no chromium/chrome/brave found on PATH (set MANGA_BROWSER=/path/to/it)")
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    slot.dir.mkdir(parents=True, exist_ok=True)
    for stale in ("SingletonLock", "SingletonSocket", "SingletonCookie"):   # left by a killed Chrome
        try:
            (slot.dir / stale).unlink()
        except OSError:
            pass
    cmd = [exe, f"--remote-debugging-port={port}", f"--user-data-dir={slot.dir}", *BROWSER_FLAGS]
    cmd += os.environ.get("MANGA_BROWSER_ARGS", "").split()
    env, xvfb_pid = None, None
    if not headed:
        xvfb = shutil.which("Xvfb")
        if xvfb:
            xp = subprocess.Popen([xvfb, "-displayfd", "1", "-screen", "0", "1280x2000x24", "-nolisten", "tcp"],
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                  start_new_session=True)
            num = (xp.stdout.readline() or "").strip()
            if num.isdigit():
                xvfb_pid = xp.pid
                env = {k: v for k, v in os.environ.items() if k != "WAYLAND_DISPLAY"}
                env["DISPLAY"] = f":{num}"
                cmd += ["--ozone-platform=x11", "--window-size=1280,2000", "--window-position=0,0"]
            else:
                xp.terminate()
        if env is None:
            print("      (no Xvfb found: using headless, which Cloudflare often rejects. "
                  "Debian: sudo apt install xvfb; or add --headed)", file=sys.stderr)
            cmd += ["--headless=new", "--window-size=1280,2000", "--user-agent=" + UA_HEADLESS_FIX]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
                            start_new_session=True)
    for _ in range(120):
        if _port_alive(port):
            info = {"port": port, "pid": proc.pid, "xvfb": xvfb_pid, "headed": bool(headed)}
            slot.info_file.write_text(json.dumps(info), encoding="utf-8")
            return info
        if proc.poll() is not None:
            _kill(xvfb_pid)
            raise RuntimeError(f"{exe} exited at once (profile {slot.dir})")
        time.sleep(0.25)
    _kill(proc.pid)
    _kill(xvfb_pid)
    raise RuntimeError("browser did not open its debugging port")


def _shutdown(slot: _Slot, info: dict | None, browser=None) -> None:
    """Close the slot's Chrome gracefully (so cookies are written) and forget it. Caller holds the gate."""
    if info:
        if browser is not None:
            try:
                browser.new_browser_cdp_session().send("Browser.close")
            except Exception:
                _kill(info.get("pid"))
        else:
            _kill(info.get("pid"))                      # no live connection (error path): ask it to quit
        for _ in range(40):
            if not _port_alive(int(info["port"])):
                break
            time.sleep(0.25)
        else:
            _kill(info.get("pid"))
            time.sleep(1)
            if _port_alive(int(info["port"])):
                _kill(info.get("pid"), signal.SIGKILL)
        _kill(info.get("xvfb"))
    try:
        slot.info_file.unlink()
    except OSError:
        pass


class Lease:
    """One user of one profile slot. .cdp is the debugging URL; release() gives the place back."""

    def __init__(self, slot: _Slot, token: _Flock, info: dict):
        self.slot, self._token, self.info = slot, token, info
        self.cdp = f"http://127.0.0.1:{info['port']}"
        self.profile = slot.dir
        self._done = False

    def release(self, browser=None) -> None:
        """Leave the slot. If nobody else is in it, close its Chrome (pass the Playwright browser
        object when you have one: it is asked to close itself, which saves the cookies cleanly)."""
        if self._done:
            return
        self._done = True
        gate = _Flock(self.slot.gate_path)
        try:
            gate.lock()
            self._token.unlock()
            self._token.close()
            for _ in range(4):          # a search elsewhere may be probing a token this very moment
                if self.slot.users() > 0:
                    break
                time.sleep(0.15)
            else:
                _shutdown(self.slot, self.slot.info() or self.info, browser)
        finally:
            gate.unlock()
            gate.close()


def _try_join(slot: _Slot, headed: bool) -> Lease | None:
    gate = _Flock(slot.gate_path)
    try:
        gate.lock()
        users = slot.users()
        info = slot.info()
        if users >= TABS_PER_PROFILE:
            return None
        if info and bool(info.get("headed")) != bool(headed):
            if users:                                   # busy in the other mode: leave it alone
                return None
            _shutdown(slot, info)                       # idle: reopen it in the wanted mode
            info = None
        if not info and users:
            return None                                 # a crashed browser still has users: let them end
        token = None
        for k in range(TABS_PER_PROFILE):
            t = _Flock(slot.token_path(k))
            if t.try_lock():
                token = t
                break
            t.close()
        if token is None:
            return None
        try:
            if not info:
                info = _launch(slot, headed)
        except Exception:
            token.unlock()
            token.close()
            raise
        return Lease(slot, token, info)
    finally:
        gate.unlock()
        gate.close()


def acquire(headed: bool = False, wait: float = WAIT_LIMIT, say=None) -> Lease:
    """Get a place in the least busy profile slot; wait until one frees up when all are full."""
    slots = [_Slot(n) for n in range(1, POOL_SIZE + 1)]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    t0, told = time.time(), False
    while True:
        with _thread_lock:
            # idle slots first (a fresh browser is the most independent), then the emptiest open one
            order = sorted(slots, key=lambda s: (s.users(), s.n))
            for s in order:
                lease = _try_join(s, headed)
                if lease:
                    return lease
        if time.time() - t0 > wait:
            raise RuntimeError(f"all {POOL_SIZE} browser profiles stayed busy for {int(wait)}s")
        if not told and time.time() - t0 > 3:
            told = True
            msg = f"      (all {POOL_SIZE} browser profiles are busy: waiting for one to free up)"
            (say or (lambda m: print(m, file=sys.stderr, flush=True)))(msg)
        time.sleep(0.7)


@contextmanager
def lease(headed: bool = False, say=None):
    L = acquire(headed, say=say)
    try:
        yield L
    finally:
        L.release()


if __name__ == "__main__":      # python cf_pool.py  -> show the slots
    for n in range(1, POOL_SIZE + 1):
        s = _Slot(n)
        i = s.info()
        print(f"profile{n}: {s.users()}/{TABS_PER_PROFILE} in use, "
              + (f"browser on port {i['port']}" + (" (headed)" if i.get('headed') else "") if i else "closed"))
