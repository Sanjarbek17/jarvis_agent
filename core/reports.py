"""Reports Sanjar must get (ticket 00cdb662): the end of a builder-critic loop, and a pending-report file so a
report survives a restart between "ticket Done" and "Sanjar told"."""
import json
import re
from pathlib import Path

from .paths import VAR

PENDING = VAR / "state" / "pending_reports"
LOOP_TAGS = ("[BC Loop", "[Story Loop", "[Scenario 01 Loop")
_ROUND = re.compile(r"\bR(\d+)/(\d+)\]")


def loop_tag(title: str) -> str:
    """The loop a ticket title belongs to ('[BC Loop slug'), or ''."""
    t = title.strip()
    if not t.startswith(LOOP_TAGS):
        return ""
    return t.split(" R", 1)[0] if _ROUND.search(t) else t.split("]", 1)[0]


def is_loop_end(card, siblings=()) -> bool:
    """Whether a finished loop ticket was the real end of its loop (PASS or max rounds; a stop is Sanjar's own
    doing). Judged from the loop's own state, never from missing tickets: a running loop whose next ticket isn't
    on the board yet (a builder that forgot queue-next, ticket 745e8253) is NOT an end; Jarvis repairs that
    (bcloop.repair_stalled) instead of telling Sanjar. Only loops whose state can't be read here (other server,
    story/scenario loops) fall back to the sibling check."""
    tag = loop_tag(card.title)
    if not tag:
        return False
    if tag.startswith("[BC Loop "):
        from . import bcloop
        status = bcloop.status_of(getattr(card, "project", ""), tag[len("[BC Loop "):])
        if status:
            return status in ("passed", "max_rounds")
    return not any(t.ref != card.ref and t.title.startswith(tag) and t.jarvis in ("Queued", "Working") for t in siblings)


def save(ref: str, args: dict) -> None:
    PENDING.mkdir(parents=True, exist_ok=True)
    (PENDING / f"{ref}.json").write_text(json.dumps(args))


def clear(ref: str) -> None:
    (PENDING / f"{ref}.json").unlink(missing_ok=True)


def pending() -> list[tuple[str, dict]]:
    out = []
    for p in sorted(PENDING.glob("*.json")) if PENDING.exists() else []:
        try:
            out.append((p.stem, json.loads(p.read_text())))
        except (OSError, json.JSONDecodeError):
            p.unlink(missing_ok=True)
    return out
