"""Mask known secret values before a worker's output is written to var/logs (ticket faeb2b09).

The secrets are the secret-looking values of every project's `.env` under ~/dev (same rules as
scripts/redact_logs.py, which cleans logs written earlier). `wrap(cmd)` puts scripts/mask_pipe.py in front of a worker
command: the worker's output goes through a pipe, each line is masked, and only then reaches the log file.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
_CACHE: dict = {"at": 0.0, "table": []}
_TTL = 60.0


def _redact_mod():
    scripts = str(HERE / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import redact_logs
    return redact_logs


def table(dev: Path | None = None, fresh: bool = False) -> list[tuple[str, str]]:
    """[(text to find, NAME)], longest first. Cached for a minute so a busy log doesn't re-read every .env."""
    if not fresh and dev is None and _CACHE["table"] and time.time() - _CACHE["at"] < _TTL:
        return _CACHE["table"]
    rl = _redact_mod()
    secrets = rl.secrets_from(dev or Path.home() / "dev")
    tab = sorted(((v, n) for val, n in secrets.items() for v in rl.variants(val)), key=lambda t: -len(t[0]))
    if dev is None:
        _CACHE.update(at=time.time(), table=tab)
    return tab


def mask(text: str, tab: list[tuple[str, str]] | None = None) -> str:
    """`text` with every known secret value replaced by [REDACTED:NAME]. Never raises: on error the text is withheld."""
    try:
        return _redact_mod().redact_text(text, table() if tab is None else tab)[0]
    except Exception as e:   # a broken mask must not leak the raw line
        return f"[log line withheld: masking failed ({type(e).__name__})]\n"


def wrap(cmd: list[str]) -> list[str]:
    """`cmd` run through the masking pipe; its output (stdout+stderr) comes out masked."""
    return [sys.executable, str(HERE / "scripts" / "mask_pipe.py"), "--", *cmd]
