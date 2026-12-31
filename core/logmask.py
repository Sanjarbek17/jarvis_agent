"""Mask known secret values before a worker's output is written to var/logs (ticket faeb2b09).

The secrets are the secret-looking values of every project's `.env` under ~/dev (same rules as
scripts/redact_logs.py, which cleans logs written earlier). `wrap(cmd)` puts scripts/mask_pipe.py in front of a worker
command: the worker's output goes through a pipe, each line is masked, and only then reaches the log file.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

from core import secretmask
from scripts.redact_logs import build_table

HERE = Path(__file__).resolve().parent.parent
_CACHE: dict = {"at": 0.0, "table": []}
_TTL = 60.0


def table(dev: Path | None = None, fresh: bool = False) -> list[tuple[str, str]]:
    """[(text to find, NAME)], longest first. Cached for a minute so a busy log doesn't re-read every .env."""
    if not fresh and dev is None and _CACHE["table"] and time.time() - _CACHE["at"] < _TTL:
        return _CACHE["table"]
    secrets = secretmask.secrets_from(dev or Path.home() / "dev")
    tab = build_table(secrets)
    if dev is None:
        _CACHE.update(at=time.time(), table=tab)
    return tab


def mask(text: str, tab: list[tuple[str, str]] | None = None) -> str:
    """`text` with every known secret value replaced by [REDACTED:NAME]. Never raises: on error the text is withheld."""
    try:
        return secretmask.redact_text(text, table() if tab is None else tab)[0]
    except Exception as e:   # a broken mask must not leak the raw line
        return f"[log line withheld: masking failed ({type(e).__name__})]\n"


def wrap(cmd: list[str]) -> list[str]:
    """`cmd` run through the masking pipe; its output (stdout+stderr) comes out masked."""
    return [sys.executable, str(HERE / "scripts" / "mask_pipe.py"), "--", *cmd]


def unwrap(cmd) -> tuple:
    """The command inside a `wrap()`ped one; a command that is not wrapped comes back unchanged."""
    cmd = tuple(cmd)
    return cmd[cmd.index("--") + 1:] if "--" in cmd[:3] else cmd
