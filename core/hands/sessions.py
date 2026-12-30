"""Sessions: who controls the Mac, and whether that session was stopped (ticket ca72dfe4: split of core/hands.py)."""
from __future__ import annotations      # the osascript / open wrappers run it with macOS's own Python 3.9

import contextlib
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

from ..paths import VAR

HERE = Path(__file__).resolve().parents[2]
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



# --- sessions ------------------------------------------------------------------------------------

def clean(key: str) -> str:
    return re.sub(r"[^\w.-]", "_", key)[:120] or "unknown"



def session() -> str:
    """This process's session. Workers started before this existed only have their owner."""
    if key := os.environ.get("JARVIS_HANDS") or os.environ.get("JARVIS_OWNER"):
        return clean(key)
    return f"manual.{os.getpid()}"


def owner_of(key: str) -> str:
    return key.split(".", 1)[0]


def folder(key: str) -> Path:
    return DIR / "sessions" / key


def quiet_needed(key: str) -> float:
    return QUIET.get(owner_of(key), QUIET_OTHERS)

def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(text)
    os.replace(tmp, path)



def stop_session(key: str, why: str = "touch") -> None:
    if not (folder(key) / "stopped").exists():
        write_atomic(folder(key) / "stopped", json.dumps({"at": time.time(), "why": why}))


def stopped(key: str = "") -> str:
    """Why this session was stopped: "touch" (he used the Mac), "ended" (the job was stopped), "" = it wasn't."""
    try:
        return json.loads((folder(key or session()) / "stopped").read_text()).get("why") or "touch"
    except FileNotFoundError:
        return ""
    except (OSError, ValueError):
        return "touch"


def all_sessions() -> list[str]:
    try:
        return [d.name for d in (DIR / "sessions").iterdir() if d.is_dir()]
    except OSError:
        return []



def refuse_if_stopped(key: str) -> None:
    if why := stopped(key):
        raise Refused(STOPPED_TEXT if why == "touch" else ENDED_TEXT)



def told(key: str = "") -> bool:
    """True the second time: a stopped worker is told once, whatever it does next (its killed command can't say why)."""
    f = folder(key or session()) / "told"
    if f.exists():
        return True
    write_atomic(f, "")
    return False



def mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0



def register(key: str, pid: int, born: float) -> None:
    write_atomic(folder(key) / f"pid.{pid}", str(born))


def registered(key: str) -> dict[int, float]:
    out = {}
    with contextlib.suppress(OSError):
        for f in folder(key).glob("pid.*"):
            with contextlib.suppress(ValueError, OSError):
                out[int(f.name[4:])] = float(f.read_text())
    return out

