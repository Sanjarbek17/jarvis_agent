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


def is_loop_end(card, siblings) -> bool:
    """A finished loop ticket that leaves no other ticket of its loop open: the loop ended (PASS or max rounds,
    or its last ticket failed). A Critic REVISE queues the next Builder before it finishes, so that one has a sibling."""
    tag = loop_tag(card.title)
    if not tag:
        return False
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
