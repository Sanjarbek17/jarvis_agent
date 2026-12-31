"""Never put a ticket back on the queue while another open ticket already carries its follow-up (ticket 6e115263).

Root cause: queue_ticket (and add_to_ticket on a finished ticket) re-queued whatever the lead named, and the only
"check the board first" was a habit in the lead's head; on a worker report nothing in the code looked for an open
ticket that already names this one (3245ed9a was finishing 5018f892's merge), so the lead redid the step."""
import re

from . import board, localboard

MIN_REF = 6


def covering(ref: str, tickets, text_of) -> str:
    """Ref of an open ticket (not this one) that names `ref` in its title or text ('' = none).
    tickets: objects with ref/title/status/jarvis; text_of(t) gives their text."""
    ref = (ref or "").strip().lower()
    if len(ref) < MIN_REF:
        return ""
    pat = re.compile(r"(?<![0-9a-f])" + re.escape(ref) + r"(?![0-9a-f])")
    for t in tickets:
        if t.ref == ref or board.finished(t):
            continue
        if pat.search(f"{t.title}\n{text_of(t)}".lower()):
            return t.ref
    return ""


async def open_cover(t, project: str) -> str:
    """The same for a real ticket: looks at every ticket on its board."""
    local = localboard.is_local(project)
    text_of = (lambda x: localboard.details(x.ref)["text"]) if local else (lambda x: "")
    return covering(t.ref, await board.all_tickets(project), text_of)
