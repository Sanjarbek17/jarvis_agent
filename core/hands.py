"""Hands off when Sanjar touches the Mac (ticket 1f6f9959): "if i touch my mac whatever it is it should stop
controlling my mac". The one place every path that controls the Mac goes through.

Root cause it fixes: nothing that controls the Mac ever looked at his real input. A reel search clicked, typed and
brought Chrome to the front for two hours (30 Dec), and his touches meant nothing to it.

How it works:
- One small watcher process (scripts/hands_watch.py, started when needed) listens to all input with a listen-only
  event tap. macOS stamps every event a program makes with that program's pid; events from the real mouse, trackpad
  and keyboard have 0. So real input is known from Jarvis's own without guessing by time.
- Whoever controls the Mac belongs to a *session*: one worker process, one Mac task, one app remote control
  ($JARVIS_HANDS, set by `env()` for everything a launcher starts, detached children too).
- begin() before controlling: refuses if the session was stopped, if he is using the Mac, or if nothing can watch.
  check() before every single click or key.
- A real touch marks every session that has controlled the Mac as stopped (for good: a stopped job never resumes by
  itself) and kills the commands that were controlling it. The worker itself lives on, to report why it stopped.
- `osascript` and `open` in a worker's PATH are scripts/hands_bin/*, which ask here first. A program that posts
  events itself, or opens a visible automated browser, is found by the watcher and treated the same.

Only the standard library here (other projects' scripts and the hooks import it); the watcher alone needs Quartz.
"""
from __future__ import annotations      # the osascript / open wrappers run it with macOS's own Python 3.9

import calendar
import contextlib
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import NamedTuple

from .paths import ROOT, VAR, under_tests

HERE = Path(__file__).resolve().parent.parent
BIN = HERE / "scripts" / "hands_bin"
DIR = VAR / "state" / "hands"
AUTOMATION = VAR / "state" / "automation_input"     # scripts/mac.py's mark of its own input (also for the guard)
IS_MAC = sys.platform == "darwin"

EXIT = 75                       # what a refused command exits with (EX_TEMPFAIL)
QUIET = {"mac": 5.0, "run": 0.0, "remote": 0.0, "manual": 0.0}   # his own direct requests; everything else:
QUIET_OTHERS = 60.0             # a ticket or the poster starts controlling only after he's been away this long
HEARTBEAT_MAX = 10.0            # a watcher silent for longer sees nothing: no control without it
KILL_AFTER = 0.4                # seconds from the polite signal to the hard one

STOPPED_TEXT = ("STOPPED: Sanjar touched the Mac, so everything controlling it was stopped. This job may not control the "
                "Mac any more: no clicks, keys, scrolling, windows or his Chrome, and don't look for another way. Finish "
                "what needs no control, and say in your summary that you stopped because he used the Mac.")
ENDED_TEXT = "STOPPED: this job was stopped, so it may not control the Mac any more."
BUSY_TEXT = ("NOT DONE: Sanjar is using the Mac right now, so nothing may control it. Do the parts that need no control; "
             "try again only after he's been away for a while, otherwise say in your summary that it's left for this reason.")
BLIND_TEXT = "NOT DONE: the watcher for Sanjar's own input isn't running, and without it nothing may control the Mac: "


class Refused(Exception):
    """This session may not control the Mac (now, or ever again)."""


class Proc(NamedTuple):
    ppid: int
    born: float
    command: str
    env: str = ""       # its environment, for processes macOS lets us read


# --- sessions ------------------------------------------------------------------------------------

def _clean(key: str) -> str:
    return re.sub(r"[^\w.-]", "_", key)[:120] or "unknown"


def env(owner: str, base: dict | None = None) -> dict:
    """The environment for something Jarvis starts that may control the Mac: a new session of `owner` (a ticket ref,
    "mac", "run", the poster). Everything it starts inherits it. Starts the watcher, without waiting for it."""
    e = dict(os.environ if base is None else base)
    e["JARVIS_OWNER"] = owner
    if IS_MAC:
        e["JARVIS_HANDS"] = _clean(f"{owner}.{time.time_ns() // 1_000_000:x}")
        rest = [p for p in e.get("PATH", "/usr/bin:/bin").split(":") if p and p != str(BIN)]
        e["PATH"] = ":".join([str(BIN), *rest])
        _start_watcher()
    return e


def session() -> str:
    """This process's session. Workers started before this existed only have their owner."""
    if key := os.environ.get("JARVIS_HANDS") or os.environ.get("JARVIS_OWNER"):
        return _clean(key)
    return f"manual.{os.getpid()}"


def owner_of(key: str) -> str:
    return key.split(".", 1)[0]


def _folder(key: str) -> Path:
    return DIR / "sessions" / key


def quiet_needed(key: str) -> float:
    return QUIET.get(owner_of(key), QUIET_OTHERS)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(text)
    os.replace(tmp, path)


def stop_session(key: str, why: str = "touch") -> None:
    if not (_folder(key) / "stopped").exists():
        _write(_folder(key) / "stopped", json.dumps({"at": time.time(), "why": why}))


def stopped(key: str = "") -> str:
    """Why this session was stopped: "touch" (he used the Mac), "ended" (the job was stopped), "" = it wasn't."""
    try:
        return json.loads((_folder(key or session()) / "stopped").read_text()).get("why") or "touch"
    except FileNotFoundError:
        return ""
    except (OSError, ValueError):
        return "touch"


def sessions() -> list[str]:
    try:
        return [d.name for d in (DIR / "sessions").iterdir() if d.is_dir()]
    except OSError:
        return []


def _refuse_if_stopped(key: str) -> None:
    if why := stopped(key):
        raise Refused(STOPPED_TEXT if why == "touch" else ENDED_TEXT)


def begin(key: str = "", register: bool = True) -> str:
    """Call before controlling the Mac. Raises Refused if this session may not. register: this command is part of the
    control, so a touch kills it (not for a long-lived helper that checks by itself)."""
    key = key or session()
    _refuse_if_stopped(key)
    if why := _watch_problem():
        raise Refused(BLIND_TEXT + why)
    if not (_folder(key) / "began").exists() and in_use(quiet_needed(key)):
        raise Refused(BUSY_TEXT)
    if register:
        procs = snapshot()
        for pid in chain(os.getpid(), procs):
            _register(key, pid, procs[pid].born)
    _write(_folder(key) / "began", str(time.time()))
    _refuse_if_stopped(key)
    return key


def check(key: str = "") -> None:
    """Call before every single click, key, scroll and window change."""
    _refuse_if_stopped(key or session())
    if not _alive_watcher():
        raise Refused(BLIND_TEXT + "it stopped")


def told(key: str = "") -> bool:
    """True the second time: a stopped worker is told once, whatever it does next (its killed command can't say why)."""
    f = _folder(key or session()) / "told"
    if f.exists():
        return True
    _write(f, "")
    return False


# --- when did he last touch it --------------------------------------------------------------------

def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _idle_seconds() -> float:
    import Quartz
    return Quartz.CGEventSourceSecondsSinceLastEventType(Quartz.kCGEventSourceStateHIDSystemState,
                                                         Quartz.kCGAnyInputEventType)


def last_touch() -> float:
    """When he last touched the Mac (epoch). Exact while the watcher runs; before that the last input of any kind,
    unless Jarvis made it itself."""
    if _alive_watcher():
        return _mtime(DIR / "last_touch")
    if under_tests() or not IS_MAC:
        return 0.0
    try:
        at = time.time() - _idle_seconds()
    except Exception:
        return time.time()                   # can't tell: as if he's there
    return 0.0 if at <= _mtime(AUTOMATION) + 1 else at


def in_use(within: float = QUIET_OTHERS) -> bool:
    """Has he touched the Mac in the last `within` seconds?"""
    return within > 0 and time.time() - last_touch() < within


# --- the watcher ----------------------------------------------------------------------------------

def _watcher() -> dict:
    try:
        return json.loads((DIR / "watcher.json").read_text())
    except (OSError, ValueError):
        return {}


def _alive_watcher() -> bool:
    w = _watcher()
    if not w.get("ok") or time.time() - _mtime(DIR / "heartbeat") > HEARTBEAT_MAX:
        return False
    try:
        os.kill(int(w["pid"]), 0)
    except (OSError, KeyError, ValueError):
        return False
    return True


def _start_watcher() -> None:
    """Start it if none runs (a second one leaves at once: they share a lock)."""
    if under_tests() or not IS_MAC or _alive_watcher():
        return
    python = next((p for p in (HERE / ".venv/bin/python", ROOT / ".venv/bin/python") if p.exists()), Path(sys.executable))
    e = {k: v for k, v in os.environ.items() if k not in ("JARVIS_HANDS", "JARVIS_OWNER")}
    with contextlib.suppress(OSError):
        subprocess.Popen([str(python), str(HERE / "scripts/hands_watch.py")], cwd=str(HERE), env=e,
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


# --- processes ------------------------------------------------------------------------------------

_LINE = re.compile(r"\s*(\d+)\s+(\d+)\s+(\w{3}\s+\w{3}\s+\d+\s+[\d:]+\s+\d{4})\s+(.*)")
_ENV = re.compile(r"(?:^|\s)(JARVIS_HANDS|JARVIS_OWNER)=(\S+)")
_ENGINES = {"claude", "agy"}                  # the AI itself: it lives on to report
_SHELLS = {"sh", "bash", "zsh", "dash", "fish", "login"}
_BROWSER = re.compile(r"/(Google Chrome|Google Chrome for Testing|Chromium|firefox|Microsoft Edge|Brave Browser)(\s|$)")


def _ps(*flags: str) -> str:
    r = subprocess.run(["/bin/ps", "-axww", *flags], capture_output=True, timeout=10,
                       env={"LC_ALL": "C", "TZ": "UTC", "PATH": "/bin:/usr/bin"})
    return r.stdout.decode(errors="replace")


def snapshot() -> dict[int, Proc]:
    """Every process: parent, start time, command line, environment. ps glues the environment onto the arguments, so
    it's asked for both and the difference is the environment: a command that only mentions JARVIS_HANDS=x isn't x."""
    plain = {}
    for line in _ps("-o", "pid=,command=").splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit():
            plain[int(pid)] = command.strip()
    out: dict[int, Proc] = {}
    for line in _ps("-E", "-o", "pid=,ppid=,lstart=,command=").splitlines():
        if m := _LINE.match(line):
            pid, full, args = int(m[1]), m[4].strip(), plain.get(int(m[1]))
            if args is None or not full.startswith(args):
                args, env_text = full, ""              # it changed between the two looks: claim nothing about it
            else:
                env_text = full[len(args):]
            with contextlib.suppress(ValueError):
                born = calendar.timegm(time.strptime(" ".join(m[3].split()), "%a %b %d %H:%M:%S %Y"))
                out[pid] = Proc(int(m[2]), float(born), args, env_text)
    return out


def _program(p: Proc) -> str:
    return p.command.split(" ", 1)[0].rsplit("/", 1)[-1].lstrip("-")


def _boundary(p: Proc) -> bool:
    """The AI above the control. Never killed for a touch."""
    return _program(p) in _ENGINES or p.command[:400].split(" -", 1)[0].rsplit("/", 1)[-1] in _ENGINES


def session_of(pid: int, procs: dict[int, Proc]) -> str:
    """The session a process belongs to by its environment, or its nearest ancestor's ("" = nothing of Jarvis's)."""
    seen: set[int] = set()
    while pid > 1 and pid in procs and pid not in seen:
        seen.add(pid)
        found = dict(_ENV.findall(procs[pid].env))
        if key := found.get("JARVIS_HANDS") or found.get("JARVIS_OWNER"):
            return _clean(key)
        pid = procs[pid].ppid
    return ""


def chain(pid: int, procs: dict[int, Proc]) -> list[int]:
    """This process and the ones above it that belong to the same command, up to (not including) the AI, or whatever
    launched the session.
    Outside any session (typed in a terminal) it ends at the shell."""
    out: list[int] = []
    ours = session_of(pid, procs)
    while pid > 1 and pid in procs and pid not in out:
        p = procs[pid]
        if _boundary(p) or (_program(p) in _SHELLS if not ours else session_of(pid, procs) != ours):
            break
        out.append(pid)
        pid = p.ppid
    return out


def descendants(pids, procs: dict[int, Proc]) -> set[int]:
    kids: dict[int, list[int]] = {}
    for pid, p in procs.items():
        kids.setdefault(p.ppid, []).append(pid)
    out: set[int] = set()
    todo = list(pids)
    while todo:
        for k in kids.get(todo.pop(), []):
            if k not in out:
                out.add(k)
                todo.append(k)
    return out


def _register(key: str, pid: int, born: float) -> None:
    _write(_folder(key) / f"pid.{pid}", str(born))


def registered(key: str) -> dict[int, float]:
    out = {}
    with contextlib.suppress(OSError):
        for f in _folder(key).glob("pid.*"):
            with contextlib.suppress(ValueError, OSError):
                out[int(f.name[4:])] = float(f.read_text())
    return out


def _same(pid: int, born: float, procs: dict[int, Proc]) -> bool:
    return pid in procs and abs(procs[pid].born - born) < 1.5


def visible_browser(p: Proc) -> bool:
    """A browser window driven by a script on his screen. His own Chrome has no remote-debugging switch."""
    return (bool(_BROWSER.search(p.command.split(" --", 1)[0] + " ")) and "--remote-debugging-" in p.command
            and "--headless" not in p.command and "--type=" not in p.command)


def _controls(p: Proc) -> bool:
    return _program(p) in ("osascript", "cliclick") or visible_browser(p)


def kill(pids: dict[int, float], wait: bool = True) -> None:
    """Stop exactly these processes (pid -> start time): politely, then for sure."""
    def signal_all(sig: int, procs: dict[int, Proc]) -> list[int]:
        hit = []
        for pid, born in pids.items():
            if pid > 1 and pid != os.getpid() and _same(pid, born, procs):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, sig)
                    hit.append(pid)
        return hit

    if not pids or not signal_all(signal.SIGTERM, snapshot()):
        return

    def finish() -> None:
        time.sleep(KILL_AFTER)
        signal_all(signal.SIGKILL, snapshot())

    if wait:
        finish()
    else:
        threading.Thread(target=finish, daemon=True).start()


def control_pids(key: str, procs: dict[int, Proc]) -> dict[int, float]:
    """What of this session controls the Mac right now: its registered commands with everything under them, and any
    AppleScript or visible automated browser of its."""
    tops = {pid for pid, born in registered(key).items() if _same(pid, born, procs)}
    for pid, p in procs.items():
        if _controls(p) and session_of(pid, procs) == key:
            tops.update(chain(pid, procs))
    return {pid: procs[pid].born for pid in tops | descendants(tops, procs) if pid in procs and not _boundary(procs[pid])}


def kill_control(key: str) -> None:
    kill(control_pids(key, snapshot()))


def stop_owner(owner: str, root: int = 0, wait: bool = True) -> int:
    """The job itself was stopped or ended (a ticket, a Mac task): none of it may control the Mac any more, detached
    commands included. root: the worker's own pid when it's being stopped; everything under it goes too (each command
    of a worker leads its own process group, so killing the worker's group never reached them)."""
    if not IS_MAC:
        return 0
    procs = snapshot()
    if root:
        theirs = owner_of(session_of(root, procs))
        if not theirs or (owner and theirs != _clean(owner)):
            root = 0                         # that pid isn't this worker (any more): never touch a stranger's children
        owner = owner or theirs
    mine = lambda k: bool(owner) and (k == _clean(owner) or k.startswith(_clean(owner) + "."))
    keys = {k for k in sessions() if mine(k)}
    if owner:
        keys |= {k for pid, p in procs.items() if owner in p.env and mine(k := session_of(pid, procs))}
    pids = {pid: procs[pid].born for pid in descendants([root], procs)} if root else {}
    for key in keys:
        stop_session(key, "ended")
        pids.update(control_pids(key, procs))
    pids.pop(os.getpid(), None)
    kill(pids, wait)
    return len(pids)


# --- what a command does --------------------------------------------------------------------------

_ACTIVE_SCRIPT = re.compile(r"\btell\b|\bactivate\b|\bapplication\b|\bdo shell script\b|CGEvent|CGWarp|ObjC|\brun script\b|"
                            r"\bload script\b|\bkeystroke\b|\bkey code\b|\bopen location\b", re.I)


def script_controls(script: str) -> bool:
    """Can this AppleScript / JXA touch windows, apps, pointer or keys? (volume, clipboard, notifications can't)"""
    return bool(_ACTIVE_SCRIPT.search(script))


def shell_quote(args: list[str]) -> str:
    return " ".join(shlex.quote(a) for a in args)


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
            _write(DIR / "last_touch", str(now))
        hit = [k for k in sessions() if (_folder(k) / "began").exists() and not (_folder(k) / "stopped").exists()]
        for key in hit:
            stop_session(key, "touch")
        if hit:
            threading.Thread(target=lambda: [kill_control(k) for k in hit], daemon=True).start()
        return hit

    def synthetic(self, pid: int) -> None:
        """A program made input. If it's Jarvis's and never asked (its own CGEventPost), it's a controller too."""
        if pid in self.known:
            return
        self.known.add(pid)
        threading.Thread(target=self.adopt, args=(pid,), daemon=True).start()

    def adopt(self, pid: int, procs: dict[int, Proc] | None = None) -> None:
        procs = snapshot() if procs is None else procs
        key = session_of(pid, procs)
        if not key:
            return                      # not Jarvis's: his own tools, screen sharing...
        new = not (_folder(key) / "began").exists()
        for p in chain(pid, procs):
            _register(key, p, procs[p].born)
        if new and in_use(quiet_needed(key)):
            stop_session(key, "touch")
        _write(_folder(key) / "began", str(time.time()))
        if stopped(key):
            kill_control(key)

    def tidy(self) -> bool:
        """Every few seconds: find visible automated browsers, drop old folders. False = nobody needs a watcher."""
        procs, now = snapshot(), time.time()
        mine = {pid: k for pid, p in procs.items() if "JARVIS_" in p.env and (k := session_of(pid, procs))}
        for pid in mine:
            if visible_browser(procs[pid]) and pid not in self.known:
                self.known.add(pid)
                self.adopt(pid, procs)
        self.known &= set(procs)
        live = set(mine.values())
        for key in sessions():
            at = _mtime(_folder(key) / "began") or _mtime(_folder(key) / "stopped") or _mtime(_folder(key))
            if key in live or now - at < self.ACTIVE_FOR:
                self.needed_at = now
            elif now - at > self.KEEP:
                for f in _folder(key).glob("*"):
                    f.unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    _folder(key).rmdir()
        if live:
            self.needed_at = now
        return now - self.needed_at < self.ACTIVE_FOR


@contextlib.contextmanager
def watcher_lock():
    """Yields False when another watcher already runs."""
    DIR.mkdir(parents=True, exist_ok=True)
    with (DIR / "watch.lock").open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def watcher_says(ok: bool, error: str = "") -> None:
    _write(DIR / "heartbeat", "")
    _write(DIR / "watcher.json", json.dumps({"pid": os.getpid(), "ok": ok, "error": error, "at": time.time()}))


def beat() -> None:
    os.utime(DIR / "heartbeat")
