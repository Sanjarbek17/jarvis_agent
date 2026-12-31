"""Jarvis files a cause ticket for his own mistakes by himself (Sanjar, 2026-12-31, ticket 7622f672).

Root cause of "only when Sanjar asks": the rule lived in memory and chats, never in the lead's own prompt, and a
worker report or [UPDATE] turn offers an easier way out (redo the step, or reply NO_REPLY). So the rule is now in the
system prompt and in the report prompt, and this module is the tool behind it: one call files the ticket, refuses a
passing failure and refuses a duplicate of one that is still open."""
import re
from typing import NamedTuple

from . import board, localboard, origin, tickettext
from . import runner as runner_mod

PROJECT = "Jarvis"
PREFIX = "Why Jarvis erred: "
MIN_REF = 6  # a shorter ref would match by substring anywhere
_WORDS = re.compile(r"[a-z0-9]{4,}")
_STOP = {"jarvis", "that", "this", "with", "from", "into", "ticket", "tickets", "wrong", "server", "again", "when",
         "must", "cause", "mistake", "erred"}


class Open(NamedTuple):
    ref: str
    title: str
    text: str = ""


def _keys(text: str) -> set[str]:
    return {w for w in _WORDS.findall(text.lower()) if w not in _STOP}


def passing(mistake: str, evidence: str = "") -> str:
    """Why this is only a passing failure (network, usage limit, restart): not a mistake of Jarvis's."""
    return runner_mod.passing_cause(f"{mistake}\n{evidence}")


def duplicate(title: str, about: str, open_tickets) -> str:
    """The ref of an open cause ticket that already covers this mistake ('' = none). open_tickets: objects with
    ref, title and (optionally) text. Same ticket ref named in both, or most of the same key words in the title."""
    mine = _keys(title)
    ref = (about or "").strip().lower()
    if len(ref) < MIN_REF:
        ref = ""
    for t in open_tickets:
        if not t.title.startswith(PREFIX):
            continue
        if ref and (ref in t.title.lower() or ref in (getattr(t, "text", "") or "").lower()):
            return t.ref
        theirs = _keys(t.title)
        if mine and theirs and len(mine & theirs) / min(len(mine), len(theirs)) >= 0.6:
            return t.ref
    return ""


def title(short: str) -> str:
    short = short.strip().rstrip(".")
    return short if short.startswith(PREFIX) else PREFIX + short


def request(mistake: str, noticed: str, redone: str) -> str:
    parts = [f"Jarvis (the lead) made a mistake of his own: {mistake.strip()}",
             "Find out WHY it happened (the real cause, in the code, a prompt, a rule or a missing check) and fix it at "
             "its source, so it cannot happen again. Redoing the step is not the fix."]
    if noticed.strip():
        parts.append(f"How it was noticed: {noticed.strip()}")
    if redone.strip():
        parts.append(f"What Jarvis already did about it: {redone.strip()}")
    return "\n\n".join(parts)


async def file(short_title: str, mistake: str, noticed: str, already_did: str, about_ticket: str, o, source: str) -> str:
    """The whole tool: refuse a passing failure or a duplicate, otherwise file the cause ticket."""
    if why := passing(mistake, noticed):
        return f"Nothing filed: that is a passing failure ({why}), not a mistake of yours."
    if not short_title.strip() or not mistake.strip():
        return "Nothing filed: give a short title and say what went wrong."
    if PROJECT not in board.boards():
        return "Nothing filed: the Jarvis board is not available."
    name = title(short_title)
    local = localboard.is_local(PROJECT)
    open_ = [Open(t.ref, t.title, localboard.details(t.ref)["text"] if local else "")
             for t in await board.all_tickets(PROJECT)
             if t.title.startswith(PREFIX) and not board.finished(t)]
    if dup := duplicate(name, about_ticket, open_):
        return f"Nothing filed: ticket {dup} already covers this mistake."
    text = tickettext.new_ticket(request(mistake, noticed, already_did), origin.label(o, source),
                                 done_when="The cause is stated in one plain sentence and fixed at its source, with a test.")
    t = await board.add_ticket(PROJECT, name, text, origin.label(o, source), by_sanjar=False,
                               employee="builder")      # a cause ticket always ends in a code change and a test
    return f"Filed cause ticket {t.ref}: {name}. Mention it to Sanjar in one short line only if he should know."
