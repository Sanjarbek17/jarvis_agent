"""A restart ticket is Done only once its restart happened (ticket 68ca829b).

Root cause it fixes: the worker of a "restart yourself" ticket only *schedules* the safe restart and then ends, so the
runner wrote Done at once, while the restart was still waiting (or never ran at all). Now the restart script records
the ticket here (state "waiting"), the runner holds a finished ticket as "Waiting" while its entry waits, and the
script sets "done" / "failed" when the restart is over; the runner then settles the ticket as Done / Failed.

File: <state>/restart_tickets.json  ref -> {"state": waiting|done|failed, "pid": <restart script pid>, "node": ...,
"detail": ...}. Plain json, no imports from the rest of Jarvis, so the restart script can use it too.
"""
import json
import os
import time
from pathlib import Path

NOT_TICKETS = ("", "manual", "forwarded")   # restarts that belong to no ticket
FILE_NAME = "restart_tickets.json"


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def register(path: Path, ref: str, node: str, pid: int | None = None) -> None:
    """The restart for ticket `ref` is scheduled and waiting."""
    if ref in NOT_TICKETS:
        return
    data = _load(path)
    data[ref] = {"state": "waiting", "pid": pid or os.getpid(), "node": node, "at": time.time()}
    _save(path, data)


def finish(path: Path, ref: str, ok: bool, detail: str = "") -> None:
    """The restart for `ref` is over: it happened (ok) or it didn't."""
    if ref in NOT_TICKETS:
        return
    data = _load(path)
    entry = data.get(ref)
    if entry is None:
        return
    entry.update(state="done" if ok else "failed", detail=detail)
    _save(path, data)


def set_detail(path: Path, ref: str, detail: str) -> None:
    """Record a detail/warning on a waiting restart entry before it finishes."""
    if ref in NOT_TICKETS:
        return
    data = _load(path)
    entry = data.get(ref)
    if entry is None:
        return
    entry["detail"] = detail
    _save(path, data)


def state(path: Path, ref: str) -> str:
    """"waiting" while the restart still can happen, "done", "failed" (also when its script died), or "" (none)."""
    entry = _load(path).get(ref)
    if not entry:
        return ""
    if entry.get("state") == "waiting" and not pid_alive(int(entry.get("pid") or 0)):
        return "failed"
    return entry.get("state", "")


def detail(path: Path, ref: str) -> str:
    entry = _load(path).get(ref) or {}
    if entry.get("state") == "waiting" and not pid_alive(int(entry.get("pid") or 0)):
        return "the restart process stopped before it restarted Jarvis"
    return entry.get("detail", "")


def refs(path: Path) -> list[str]:
    return list(_load(path))


def forget(path: Path, ref: str) -> None:
    data = _load(path)
    if data.pop(ref, None) is not None:
        _save(path, data)
