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


# --- files a ticket's worker already sent (ticket 6a72603f) ------------------------------------------------------
# Root cause: the worker's pictures went out through the outbox and the finish report went out separately through
# the brain, and nothing linked the two, so after he saw the pictures and answered "ok good" the report still
# described them and asked the same question again.
FILES = VAR / "state" / "ticket_files.json"      # ref -> {"at": ts, "chat": app chat the files went to}
KEEP = 30 * 86400


def _files_load() -> dict:
    try:
        return json.loads(FILES.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def note_files(ref: str, chat: str = "") -> None:
    """A worker's files for ticket `ref` reached Sanjar (first time wins: the question was asked then)."""
    if not ref:
        return
    import time
    now = time.time()
    data = {k: v for k, v in _files_load().items() if now - v.get("at", 0) < KEEP}
    data.setdefault(ref, {"at": now, "chat": chat})
    FILES.parent.mkdir(parents=True, exist_ok=True)
    FILES.write_text(json.dumps(data))


def files_sent(ref: str) -> dict:
    return _files_load().get(ref, {})


def files_answered(ref: str, chat_messages=None) -> bool:
    """He wrote in the chat the files went to after they arrived."""
    info = files_sent(ref)
    if not info:
        return False
    if chat_messages is None:
        from . import appserver
        chat = appserver.load_chat(info.get("chat", "")) if info.get("chat") else None
        chat_messages = (chat or {}).get("messages", [])
    return any(m.get("role") == "me" and float(m.get("ts") or 0) > info["at"] for m in chat_messages)
