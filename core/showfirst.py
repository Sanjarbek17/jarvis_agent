"""A ticket Sanjar wants to SEE first (ticket ec9db1d8): "show me the report before building", "Sanjar chooses first".

Root cause it fixes: nothing remembered that he had asked to see the result first, so Jarvis's automatic answer said
"approve" for him and the follow-up tickets (made by the worker, a handoff or the lead) started before he replied.

Now such a ticket is held (var/state/show_first.json) from the moment its worker starts until Sanjar replies:
- no automatic answer: its question goes to him, and the lead may not answer for him (runner._auto_answer, tools.answer_task);
- every new ticket for the same project (handoffs, workers, board.py add, the lead's tools), and any ticket naming its
  ref, is filed but NOT queued, and is queued by `release` once he has replied. Exceptions: work Sanjar asked for
  himself in the meantime (`by_sanjar`); corrections to the held ticket are log entries, not new tickets.
Ordinary tickets are untouched.
"""
import contextlib
import fcntl
import json
import os
import re
import threading
import time

from .config import STATE

HELD = STATE / "show_first.json"      # ref -> {"since": ts, "released": ts or 0, "parked": [{"ref", "project"}]}

WANTS = re.compile(
    r"\[show[- ]first\]"
    r"|\b(show|send|give|let)s? me\b[^.\n]{0,80}\b(first|before)\b"
    r"|\bsanjar (chooses|decides|picks|approves|reads it|reviews it) first\b", re.I)


def wants_first(text: str) -> bool:
    return bool(WANTS.search(text or ""))


_LOCK = threading.RLock()


@contextlib.contextmanager
def _locked():
    """One read-modify-write at a time, across threads and processes (park and release must not overwrite each other)."""
    with _LOCK:
        HELD.parent.mkdir(parents=True, exist_ok=True)
        with open(str(HELD) + ".lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield


def _load() -> dict:
    try:
        return json.loads(HELD.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(d: dict) -> None:
    tmp = HELD.with_name(HELD.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(d, indent=1))
    os.replace(tmp, HELD)


def hold(ref: str, project: str = "") -> bool:
    """Hold a ticket until Sanjar replies. False if already held or already released (his reply is not undone)."""
    ref = (ref or "").lower()
    with _locked():
        d = _load()
        if ref in d:
            return False
        d[ref] = {"since": time.time(), "released": 0, "parked": [], "project": project}
        _save(d)
        return True


def mark(ref: str, text: str, project: str = "") -> bool:
    """Hold the ticket if its text says he wants to see the result first."""
    return wants_first(text) and hold(ref, project)


def is_held(ref: str) -> bool:
    e = _load().get((ref or "").lower())
    return bool(e) and not e["released"]


def held_refs() -> list[str]:
    return [r for r, e in _load().items() if not e["released"]]


def blocking(text: str, project: str = "") -> str:
    """The held ticket a new ticket must wait for: one its text names, else one held for the same project, else ''."""
    refs = held_refs()
    for ref in refs:
        if re.search(rf"\b{re.escape(ref)}\b", (text or "").lower()):
            return ref
    d = _load()
    for ref in refs:
        if project and d[ref].get("project") == project:
            return ref
    return ""


def gate(project: str, title: str, text: str, queued: bool = True, by_sanjar: bool = False) -> str:
    """The one hold check for every board: the held ticket this new ticket waits for, or ''. Work Sanjar asked for
    himself (by_sanjar) is never held."""
    return "" if by_sanjar or not queued else blocking(f"{title}\n{text}", project)


def is_parked(ref: str) -> bool:
    """Is this ticket filed but kept off the queue until Sanjar replies?"""
    ref = (ref or "").lower()
    return any(p["ref"] == ref for e in _load().values() if not e["released"] for p in e["parked"])


def park(held_ref: str, new_ref: str, project: str) -> None:
    held_ref = (held_ref or "").lower()
    with _locked():
        d = _load()
        if held_ref in d:
            d[held_ref]["parked"].append({"ref": new_ref, "project": project})
            _save(d)


def release(ref: str) -> list[dict]:
    """Sanjar replied: work may continue. Returns the tickets that were filed but kept off the queue."""
    with _locked():
        d = _load()
        e = d.get((ref or "").lower())
        if not e or e["released"]:
            return []
        e["released"] = time.time()
        parked, e["parked"] = e["parked"], []
        _save(d)
        return parked


async def replied(ref: str) -> list[str]:
    """Sanjar replied to a held ticket: free it and queue the follow-ups that waited. Returns their refs."""
    from . import board
    queued = []
    for p in release(ref):
        t = await board.find_any(p["ref"])
        if t and t.jarvis != "Queued" and not board.finished(t):
            await board.update(t, jarvis="Queued", note=f"Sanjar replied to ticket {ref}: it can start")
            queued.append(t.ref)
    return queued
