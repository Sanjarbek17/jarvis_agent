"""A ticket Sanjar wants to SEE first (ticket ec9db1d8): "show me the report before building", "Sanjar chooses first".

Root cause it fixes: nothing remembered that he had asked to see the result first, so Jarvis's automatic answer said
"approve" for him and the follow-up tickets (made by the worker, a handoff or the lead) started before he replied.

Now such a ticket is held (var/state/show_first.json) from the moment its worker starts until Sanjar replies:
- no automatic answer: its question goes to him, and the lead may not answer for him (runner._auto_answer, tools.answer_task);
- every ticket made with its ref in the text (handoffs, board.py add, the lead's tools) is filed but NOT queued, and
  is queued by `release` once he has replied.
Ordinary tickets are untouched.
"""
import json
import re
import time

from .config import STATE

HELD = STATE / "show_first.json"      # ref -> {"since": ts, "released": ts or 0, "parked": [{"ref", "project"}]}

WANTS = re.compile(
    r"\[show[- ]first\]"
    r"|\b(show|send|give|let)s? me\b[^.\n]{0,80}\b(first|before)\b"
    r"|\bsanjar (chooses|decides|picks|approves|reads it|reviews it) first\b", re.I)


def wants_first(text: str) -> bool:
    return bool(WANTS.search(text or ""))


def _load() -> dict:
    try:
        return json.loads(HELD.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(d: dict) -> None:
    HELD.write_text(json.dumps(d, indent=1))


def hold(ref: str) -> bool:
    """Hold a ticket until Sanjar replies. False if already held or already released (his reply is not undone)."""
    d = _load()
    if ref in d:
        return False
    d[ref] = {"since": time.time(), "released": 0, "parked": []}
    _save(d)
    return True


def mark(ref: str, text: str) -> bool:
    """Hold the ticket if its text says he wants to see the result first."""
    return wants_first(text) and hold(ref)


def is_held(ref: str) -> bool:
    e = _load().get((ref or "").lower())
    return bool(e) and not e["released"]


def held_refs() -> list[str]:
    return [r for r, e in _load().items() if not e["released"]]


def blocking(text: str) -> str:
    """The held ticket a new ticket's text mentions (it is follow-up work of that ticket), else ''."""
    for ref in held_refs():
        if re.search(rf"\b{re.escape(ref)}\b", text or ""):
            return ref
    return ""


def park(held_ref: str, new_ref: str, project: str) -> None:
    d = _load()
    if held_ref in d:
        d[held_ref]["parked"].append({"ref": new_ref, "project": project})
        _save(d)


def release(ref: str) -> list[dict]:
    """Sanjar replied: work may continue. Returns the tickets that were filed but kept off the queue."""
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
