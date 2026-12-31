"""The Claude CLI on this machine: keep it on the current release, and check which model a run really used.

Ticket 00b07e81: remote workers ran on the CLI's default (Sonnet) because the node agent never passed --model,
and the CLI differed between nodes (2.1.336 .. 2.1.358).
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
import subprocess
import threading
import time

from . import accounts

log = logging.getLogger("jarvis.claudecli")

UPDATE_EVERY = 6 * 3600        # how often a node asks the CLI for a newer release
UPDATE_TIMEOUT = 3600           # the 300 MB download takes 15+ minutes on a slow node (milliy ~0.4 MB/s); a shorter cut-off never finished
STAMP = Path.home() / ".claude" / "jarvis_update_stamp"   # per machine: var/state is synced between nodes
_lock = threading.Lock()

# what no worker may run, local or on a node
DISALLOWED_TOOLS = ["Bash(sudo:*)", "Bash(git push --force:*)", "Bash(git push -f:*)",
                    "Bash(rm -rf /:*)", "Bash(rm -rf ~:*)"]


def version() -> str:
    """The installed CLI version ('2.1.358'), '' if there is no CLI or it does not answer."""
    binary = accounts.claude_cli()
    if not binary:
        return ""
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"\d+\.\d+\.\d+", out)
    return m.group(0) if m else ""


def update(force: bool = False) -> dict:
    """Run `claude update` (installs the newest release; running workers keep the old binary until they end).
    At most once per UPDATE_EVERY unless forced. Returns {"before", "after", "ran", "output"}."""
    if not _lock.acquire(blocking=False):      # one update at a time per machine; callers must not stack downloads
        v = version()
        return {"before": v, "after": v, "ran": False, "running": True, "output": "an update is already running"}
    try:
        return _update_locked(force)
    finally:
        _lock.release()


def _update_locked(force: bool) -> dict:
    before = version()
    try:
        fresh = time.time() - float(STAMP.read_text().strip()) < UPDATE_EVERY
    except (OSError, ValueError):
        fresh = False
    binary = accounts.claude_cli()
    if not binary or (fresh and not force):
        return {"before": before, "after": before, "ran": False, "output": ""}
    try:
        out = subprocess.run([binary, "update"], capture_output=True, text=True, timeout=UPDATE_TIMEOUT, stdin=subprocess.DEVNULL).stdout[-500:]
    except (OSError, subprocess.SubprocessError) as e:
        out = f"update failed: {e}"
        log.warning("claude update failed: %s", e)
    else:
        STAMP.parent.mkdir(parents=True, exist_ok=True)
        STAMP.write_text(str(time.time()))
    after = version()
    log.info("claude update on this machine: %s -> %s (%s)", before, after, " ".join(out.split())[-200:])
    return {"before": before, "after": after, "ran": True, "output": out}


def keep_current(interval: int = UPDATE_EVERY) -> threading.Thread:
    """Background thread: update now (if due) and then every `interval` seconds."""
    def loop() -> None:
        while True:
            try:
                update()
            except Exception:
                log.exception("claude update check failed")
            time.sleep(interval)
    t = threading.Thread(target=loop, name="claude-update", daemon=True)
    t.start()
    return t


def model_mismatch(requested: str, reported: str) -> str:
    """'' when the run's model is the one asked for, else a plain sentence saying what differed."""
    norm = lambda s: re.sub(r"\[.*?\]$", "", (s or "").strip())
    if not requested or not reported or norm(requested) == norm(reported):
        return ""
    return f"asked for {norm(requested)} but the CLI ran {norm(reported)}"


def init_warning(requested: str, event: dict, host: str) -> str:
    """The visible warning for a worker's stream-json init line that names another model than requested, else ''."""
    wrong = model_mismatch(requested, event.get("model", ""))
    if not wrong:
        return ""
    return f"⚠️ Wrong model: {wrong} (CLI {event.get('claude_code_version', '?')} on {host})"
