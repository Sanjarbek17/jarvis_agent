"""Never put a ticket back on the queue while another open ticket already carries its follow-up (ticket 6e115263).

Root cause: queue_ticket (and add_to_ticket on a finished ticket) re-queued whatever the lead named, and the only
"check the board first" was a habit in the lead's head; on a worker report nothing in the code looked for an open
ticket that already names this one (3245ed9a was finishing 5018f892's merge), so the lead redid the step."""
import re

from . import board, localboard

MIN_REF = 6
WORDS = r"(?:merge|merging|finish|finishing|follow-?\s?up|complete|completing)"


def _is_review(t) -> bool:
    return getattr(t, "employee", "") == "code-reviewer" or (t.title or "").lower().startswith("review:")


def covering(ref: str, tickets, text_of) -> str:
    """Ref of an open follow-up (not this one) that says merge / finish / follow-up shortly before `ref` in its title
    or text ('' = none). A ticket that merely mentions the ref, a review ticket, or a finished one does not count.
    tickets: objects with ref/title/status/jarvis/employee; text_of(t) gives their text ('' on boards that keep none)."""
    ref = (ref or "").strip().lower()
    if len(ref) < MIN_REF:
        return ""
    pat = re.compile(WORDS + r"[^\n]{0,40}?(?<![0-9a-f])" + re.escape(ref) + r"(?![0-9a-f])")
    for t in tickets:
        if t.ref == ref or board.finished(t) or _is_review(t):
            continue
        if pat.search(f"{t.title}\n{text_of(t)}".lower()):
            return t.ref
    return ""


async def open_cover(t):
    """The same for a real ticket (t.project's board): returns the covering ticket object or None. Only local boards
    keep ticket text (read in one query for all tickets); elsewhere text_of gives "" so only titles are matched."""
    bodies = localboard.bodies(t.project) if localboard.is_local(t.project) else {}
    tickets = await board.all_tickets(t.project)
    ref = covering(t.ref, tickets, lambda x: bodies.get(x.ref, ""))
    return next((c for c in tickets if c.ref == ref), None) if ref else None
