"""The watcher and the gate in front of every control (ticket ca72dfe4: split of core/hands.py)."""
from __future__ import annotations      # the osascript / open wrappers run it with macOS's own Python 3.9

import contextlib
import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from ..paths import ROOT, under_tests
from . import procs as P
from . import sessions as S

def env(owner: str, base: dict | None = None) -> dict:
    """The environment for something Jarvis starts that may control the Mac: a new session of `owner` (a ticket ref,
    "mac", "run", the poster). Everything it starts inherits it. Starts the watcher, without waiting for it."""
    e = dict(os.environ if base is None else base)
    e["JARVIS_OWNER"] = owner
    if S.IS_MAC:
        e["JARVIS_HANDS"] = S.clean(f"{owner}.{time.time_ns() // 1_000_000:x}")
        rest = [p for p in e.get("PATH", "/usr/bin:/bin").split(":") if p and p != str(S.BIN)]
        e["PATH"] = ":".join([str(S.BIN), *rest])
        _start_watcher()
    return e



def begin(key: str = "", register: bool = True) -> str:
    """Call before controlling the Mac. Raises Refused if this session may not. register: this command is part of the
    control, so a touch kills it (not for a long-lived helper that checks by itself)."""
    key = key or S.session()
    S.refuse_if_stopped(key)
    if why := _watch_problem():
        raise S.Refused(S.BLIND_TEXT + why)
    if not (S.folder(key) / "began").exists() and in_use(S.quiet_needed(key)):
        raise S.Refused(S.BUSY_TEXT)
    if register:
        procs = P.snapshot()
        for pid in P.chain(os.getpid(), procs):
            S.register(key, pid, procs[pid].born)
    S.write_atomic(S.folder(key) / "began", str(time.time()))
    S.refuse_if_stopped(key)
    return key


def check(key: str = "") -> None:
    """Call before every single click, key, scroll and window change."""
    S.refuse_if_stopped(key or S.session())
    if not _alive_watcher():
        raise S.Refused(S.BLIND_TEXT + "it stopped")



def _idle_seconds() -> float:
    import Quartz
    return Quartz.CGEventSourceSecondsSinceLastEventType(Quartz.kCGEventSourceStateHIDSystemState,
                                                         Quartz.kCGAnyInputEventType)


def last_touch() -> float:
    """When he last touched the Mac (epoch). Exact while the watcher runs; before that the last input of any kind,
    unless Jarvis made it itself."""
    if _alive_watcher():
        return S.mtime(S.DIR / "last_touch")
    if under_tests() or not S.IS_MAC:
        return 0.0
    try:
        at = time.time() - _idle_seconds()
    except Exception:
        return time.time()                   # can't tell: as if he's there
    return 0.0 if at <= S.mtime(S.AUTOMATION) + 1 else at


def in_use(within: float = S.QUIET_OTHERS) -> bool:
    """Has he touched the Mac in the last `within` seconds?"""
    return within > 0 and time.time() - last_touch() < within


# --- the watcher ----------------------------------------------------------------------------------

def _watcher() -> dict:
    try:
        return json.loads((S.DIR / "watcher.json").read_text())
    except (OSError, ValueError):
        return {}


def _alive_watcher() -> bool:
    w = _watcher()
    if not w.get("ok") or time.time() - S.mtime(S.DIR / "heartbeat") > S.HEARTBEAT_MAX:
        return False
    try:
        os.kill(int(w["pid"]), 0)
    except (OSError, KeyError, ValueError):
        return False
    return True


def _start_watcher() -> None:
    """Start it if none runs (a second one leaves at once: they share a lock)."""
    if under_tests() or not S.IS_MAC or _alive_watcher():
        return
    python = next((p for p in (S.HERE / ".venv/bin/python", ROOT / ".venv/bin/python") if p.exists()), Path(sys.executable))
    e = {k: v for k, v in os.environ.items() if k not in ("JARVIS_HANDS", "JARVIS_OWNER")}
    with contextlib.suppress(OSError):
        subprocess.Popen([str(python), str(S.HERE / "scripts/hands_watch.py")], cwd=str(S.HERE), env=e,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)


def _watch_problem(wait: float = 10.0) -> str:
    """"" once a watcher really watches, else why not."""
    if _alive_watcher():
        return ""
    asked = time.time()
    _start_watcher()
    while time.time() - asked < wait:
        if _alive_watcher():
            return ""
        w = _watcher()
        if w.get("error") and float(w.get("at") or 0) >= asked:
            return str(w["error"])
        if under_tests():
            break
        time.sleep(0.05)
    return "it didn't start"



# --- the watcher's side ---------------------------------------------------------------------------

class Watch:
    """What the watcher does with what it sees; the event tap itself is in scripts/hands_watch.py."""
    ACTIVE_FOR = 600                # seconds after the last sign of any session that the watcher stays
    KEEP = 2 * 86400                # a finished session's folder (and that it was stopped) is kept this long

    def __init__(self):
        self.known: set[int] = set()
        self.wrote_touch = 0.0
        self.needed_at = time.time()

    def touch(self) -> list[str]:
        """Real input. Marks first (every click asks before it happens), then kills beside the event tap."""
        now = time.time()
        if now - self.wrote_touch > 0.2:
            self.wrote_touch = now
            S.write_atomic(S.DIR / "last_touch", str(now))
        hit = [k for k in S.all_sessions() if (S.folder(k) / "began").exists() and not (S.folder(k) / "stopped").exists()]
        for key in hit:
            S.stop_session(key, "touch")
        if hit:
            threading.Thread(target=lambda: [P.kill_control(k) for k in hit], daemon=True).start()
        return hit

    def synthetic(self, pid: int) -> None:
        """A program made input. If it's Jarvis's and never asked (its own CGEventPost), it's a controller too."""
        if pid in self.known:
            return
        self.known.add(pid)
        threading.Thread(target=self.adopt, args=(pid,), daemon=True).start()

    def adopt(self, pid: int, procs: dict[int, P.Proc] | None = None) -> None:
        procs = P.snapshot() if procs is None else procs
        key = P.session_of(pid, procs)
        if not key:
            return                      # not Jarvis's: his own tools, screen sharing...
        new = not (S.folder(key) / "began").exists()
        for p in P.chain(pid, procs):
            S.register(key, p, procs[p].born)
        if new and in_use(S.quiet_needed(key)):
            S.stop_session(key, "touch")
        S.write_atomic(S.folder(key) / "began", str(time.time()))
        if S.stopped(key):
            P.kill_control(key)

    def tidy(self) -> bool:
        """Every few seconds: find visible automated browsers, drop old folders. False = nobody needs a watcher."""
        procs, now = P.snapshot(), time.time()
        mine = {pid: k for pid, p in procs.items() if "JARVIS_" in p.env and (k := P.session_of(pid, procs))}
        for pid in mine:
            if P.visible_browser(procs[pid]) and pid not in self.known:
                self.known.add(pid)
                self.adopt(pid, procs)
        self.known &= set(procs)
        live = set(mine.values())
        for key in S.all_sessions():
            at = S.mtime(S.folder(key) / "began") or S.mtime(S.folder(key) / "stopped") or S.mtime(S.folder(key))
            if key in live or now - at < self.ACTIVE_FOR:
                self.needed_at = now
            elif now - at > self.KEEP:
                for f in S.folder(key).glob("*"):
                    f.unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    S.folder(key).rmdir()
        if live:
            self.needed_at = now
        return now - self.needed_at < self.ACTIVE_FOR


@contextlib.contextmanager
def watcher_lock():
    """Yields False when another watcher already runs."""
    S.DIR.mkdir(parents=True, exist_ok=True)
    with (S.DIR / "watch.lock").open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def watcher_says(ok: bool, error: str = "") -> None:
    S.write_atomic(S.DIR / "heartbeat", "")
    S.write_atomic(S.DIR / "watcher.json", json.dumps({"pid": os.getpid(), "ok": ok, "error": error, "at": time.time()}))


def beat() -> None:
    os.utime(S.DIR / "heartbeat")


def reset_last_touch(at: float) -> None:
    """Start the "last touch" mark afresh as of `at` (the watcher does this once, from what it saw before it began)."""
    S.write_atomic(S.DIR / "last_touch", "")
    os.utime(S.DIR / "last_touch", (at, at))
