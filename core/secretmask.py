"""Finding the secret values of the .env files and replacing them in text (shared by core/logmask.py and scripts/redact_logs.py)."""
import base64
import json
import os
import re
import urllib.parse
from pathlib import Path

SECRET_KEY = re.compile(r"TOKEN|SECRET|PASS|PWD|API_?KEY|_KEY$|^KEY$|HASH|CREDENTIAL|PRIVATE|SESSION|_ID$", re.I)
# Names the pattern above catches whose value is a file, a time or an address, not a secret.
NOT_SECRET_KEY = re.compile(r"_(FILE|PATH|DIR|MINUTES|IP|PORT)$|PASSIVE", re.I)
# Stock default passwords are ordinary words: replacing them shreds normal text and hides nothing.
DEFAULT_WORDS = {"postgres", "postgresql", "password", "changeme", "minioadmin"}
SKIP_DIRS = {"node_modules", ".git", ".venv", "venv", "__pycache__", "Pods", "build", ".dart_tool"}
MIN_LEN = 8   # shorter values ("true", "5432") would shred ordinary text


def env_files(root: Path, depth: int = 5):
    root = root.expanduser()
    base = len(root.parts)
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        if len(Path(dirpath).parts) - base >= depth:
            dirs[:] = []
        for f in files:
            if f == ".env" or (f.startswith(".env.") and not f.endswith((".example", ".sample"))):
                yield Path(dirpath) / f


def secrets_from(root: Path) -> dict[str, str]:
    """{value: NAME}: the secret-looking values of all .env files (a value shared by two names keeps the first)."""
    found: dict[str, str] = {}
    for path in env_files(root):
        try:
            lines = path.read_text(errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines:
            m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
            if not m:
                continue
            name, val = m.group(1), m.group(2).strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
                val = val[1:-1]
            if len(val) >= MIN_LEN and SECRET_KEY.search(name) and not NOT_SECRET_KEY.search(name) \
                    and val.lower() not in DEFAULT_WORDS and not val.startswith(("http://localhost", "/")):
                found.setdefault(val, name)
    return found


def variants(val: str) -> set[str]:
    out = {val, json.dumps(val)[1:-1], urllib.parse.quote(val, safe=""), urllib.parse.quote_plus(val)}
    out.add(base64.b64encode(val.encode()).decode().rstrip("="))
    return {v for v in out if len(v) >= MIN_LEN}


def build_table(secrets: dict[str, str]) -> list[tuple[str, str]]:
    """[(text to find, NAME)], longest first."""
    return sorted(((v, n) for val, n in secrets.items() for v in variants(val)), key=lambda t: -len(t[0]))


def redact_text(text: str, table: list[tuple[str, str]]) -> tuple[str, set[str]]:
    hit: set[str] = set()
    for variant, name in table:   # longest first, so a value holding another one is replaced whole
        if variant in text:
            text = text.replace(variant, f"[REDACTED:{name}]")
            hit.add(name)
    return text, hit
