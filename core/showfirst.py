"""A ticket Sanjar wants to SEE first (ticket ec9db1d8): "show me the report before building", "Sanjar chooses first".

Root cause it fixes: nothing remembered that he had asked to see the result first, so Jarvis's automatic answer said
"approve" for him and the follow-up tickets (made by the worker, a handoff or the lead) started before he replied.

Now such a ticket is held (var/state/show_first.json) from the moment its worker starts until Sanjar replies:
- no automatic answer: its question goes to him, and the lead may not answer for him (runner._auto_answer, tools.answer_task);
- every new ticket for the same project (handoffs, workers, board.py add, the lead's tools), and any ticket naming its
  ref, is filed but NOT queued, and is queued by `release` once he has replied. Exceptions: work Sanjar asked for
  himself in the meantime (`by_sanjar`); corrections to the held ticket are log entries, not new tickets.
Ordinary tickets are untouched.

How a hold ends (ticket b3e5a60b): only these, never time or his silence.
- he replies (`replied`);
- the held ticket is marked Done on his word: the parked tickets are queued;
- it is dropped, deleted or taken off the queue: the hold ends but the parked tickets stay UNQUEUED and are reported to
  the lead, who decides (nothing starts silently);
- it is moved: the hold follows the new ticket (`transfer`);
- it is Failed (retryable) or still waiting in Needs me/Working/Queued: the hold stays.
`settle` reads the held tickets' real state, so every way of dropping, deleting or finishing one is covered.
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


DONE_STAGES = {"done", "shipped", "complete", "completed"}
GONE_STAGES = {"dropped", "cancelled", "canceled", "won't do", "archived"}


def transfer(old_ref: str, new_ref: str, project: str) -> bool:
    """The held ticket was moved to another board as new_ref: the hold (and what it parked) follows it."""
    old, new = (old_ref or "").lower(), (new_ref or "").lower()
    with _locked():
        d = _load()
        e = d.get(old)
        if not e or e["released"] or new in d:
            return False
        e["project"] = project
        d[new] = d.pop(old)
        _save(d)
        return True


def _state(ref: str, project: str):
    """'done' | 'gone' | 'live' | 'unknown' for a held ticket, from its real state on its board."""
    from . import localboard
    local = localboard.is_local(project)
    t = localboard.get(ref) if local else None
    if t is None and not local:
        return "unknown"            # another board: a read that finds nothing may be a hiccup, never end a hold on it
    if t is None:
        return "gone"               # deleted
    status = (t.status or "").lower()
    if t.jarvis == "Done" or status in DONE_STAGES:
        return "done"
    if status in GONE_STAGES or not t.jarvis:      # dropped, or taken off the queue (Jarvis column cleared)
        return "gone"
    return "live"


async def settle() -> list[dict]:
    """End the holds whose ticket was finished on his word, dropped, deleted or taken off the queue; return what the
    lead must hear: [{"held", "how", "parked": [refs left unqueued], "project"}]. Safe to call every tick."""
    out = []
    for ref in held_refs():
        e = _load().get(ref) or {}
        project = e.get("project", "")
        try:
            st = _state(ref, project)
        except Exception:
            continue                # can't tell: the hold stays
        if st == "done":
            queued = await replied(ref)
            if queued:
                out.append({"held": ref, "how": "done", "parked": queued, "project": project})
        elif st == "gone":
            parked = [p["ref"] for p in release(ref)]
            if parked:
                out.append({"held": ref, "how": "dropped", "parked": parked, "project": project})
    return out
