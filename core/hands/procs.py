"""Processes: find what belongs to a session and stop it (ticket ca72dfe4: split of core/hands.py)."""
from __future__ import annotations      # the osascript / open wrappers run it with macOS's own Python 3.9

import calendar
import contextlib
import os
import re
import signal
import subprocess
import threading
import time
from typing import NamedTuple

from . import sessions as S

class Proc(NamedTuple):
    ppid: int
    born: float
    command: str
    env: str = ""       # its environment, for processes macOS lets us read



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
            return S.clean(key)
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
        time.sleep(S.KILL_AFTER)
        signal_all(signal.SIGKILL, snapshot())

    if wait:
        finish()
    else:
        threading.Thread(target=finish, daemon=True).start()


def control_pids(key: str, procs: dict[int, Proc]) -> dict[int, float]:
    """What of this session controls the Mac right now: its registered commands with everything under them, and any
    AppleScript or visible automated browser of its."""
    tops = {pid for pid, born in S.registered(key).items() if _same(pid, born, procs)}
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
    if not S.IS_MAC:
        return 0
    procs = snapshot()
    if root:
        theirs = S.owner_of(session_of(root, procs))
        if not theirs or (owner and theirs != S.clean(owner)):
            root = 0                         # that pid isn't this worker (any more): never touch a stranger's children
        owner = owner or theirs
    mine = lambda k: bool(owner) and (k == S.clean(owner) or k.startswith(S.clean(owner) + "."))
    keys = {k for k in S.all_sessions() if mine(k)}
    if owner:
        keys |= {k for pid, p in procs.items() if owner in p.env and mine(k := session_of(pid, procs))}
    pids = {pid: procs[pid].born for pid in descendants([root], procs)} if root else {}
    for key in keys:
        S.stop_session(key, "ended")
        pids.update(control_pids(key, procs))
    pids.pop(os.getpid(), None)
    kill(pids, wait)
    return len(pids)

