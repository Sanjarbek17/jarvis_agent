"""Redact the secret values of every project's `.env` under ~/dev from the worker logs (var/logs).

    redact_logs.py                 dry run: key names and file counts only
    redact_logs.py --apply         replace each value with [REDACTED:<NAME>] in place
    --logs DIR   log folder (default: this checkout's var/logs)     --dev DIR   projects root (default ~/dev)

Run it where the logs live (the Mac for the Mac's logs). Never prints a value. A file is only rewritten if every line
that was valid JSON before still is, and files touched in the last 2 minutes (in use) are skipped.
"""
import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.parse
from collections import defaultdict
from pathlib import Path

SECRET_KEY = re.compile(r"TOKEN|SECRET|PASS|PWD|API_?KEY|_KEY$|^KEY$|HASH|CREDENTIAL|PRIVATE|SESSION|_ID$", re.I)
SKIP_DIRS = {"node_modules", ".git", ".venv", "venv", "__pycache__", "Pods", "build", ".dart_tool"}
MIN_LEN = 8   # shorter values ("true", "5432") would shred ordinary text
IN_USE_SECONDS = 120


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
            if len(val) >= MIN_LEN and SECRET_KEY.search(name) and not val.startswith(("http://localhost", "/")):
                found.setdefault(val, name)
    return found


def variants(val: str) -> set[str]:
    out = {val, json.dumps(val)[1:-1], urllib.parse.quote(val, safe=""), urllib.parse.quote_plus(val)}
    out.add(base64.b64encode(val.encode()).decode().rstrip("="))
    return {v for v in out if len(v) >= MIN_LEN}


def valid_json_lines(text: str) -> int:
    n = 0
    for line in text.splitlines():
        try:
            json.loads(line)
            n += 1
        except ValueError:
            pass
    return n


def redact_text(text: str, table: list[tuple[str, str]]) -> tuple[str, set[str]]:
    hit: set[str] = set()
    for variant, name in table:   # longest first, so a value holding another one is replaced whole
        if variant in text:
            text = text.replace(variant, f"[REDACTED:{name}]")
            hit.add(name)
    return text, hit


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--logs", default=str(Path(__file__).resolve().parent.parent / "var" / "logs"))
    ap.add_argument("--dev", default="~/dev")
    a = ap.parse_args(argv)
    logs = Path(a.logs)
    secrets = secrets_from(Path(a.dev))
    table = sorted(((v, n) for val, n in secrets.items() for v in variants(val)), key=lambda t: -len(t[0]))
    print(f"{len(secrets)} secret values from {len(set(secrets.values()))} key names")
    per_name: dict[str, int] = defaultdict(int)
    changed = skipped = broken = 0
    for f in sorted(p for p in logs.iterdir() if p.is_file()):
        if time.time() - f.stat().st_mtime < IN_USE_SECONDS:
            skipped += 1
            continue
        text = f.read_text(errors="surrogateescape")
        new, hit = redact_text(text, table)
        if not hit:
            continue
        if valid_json_lines(new) < valid_json_lines(text):
            broken += 1
            print(f"NOT touched (would break JSON): {f.name} ({', '.join(sorted(hit))})")
            continue
        for n in hit:
            per_name[n] += 1
        changed += 1
        if a.apply:
            tmp = f.with_name(f.name + ".redact-tmp")
            tmp.write_text(new, errors="surrogateescape")
            os.replace(tmp, f)
    verb = "redacted" if a.apply else "would redact"
    print(f"{verb} {changed} files; skipped {skipped} in use; {broken} left alone")
    for n, c in sorted(per_name.items(), key=lambda t: -t[1]):
        print(f"  {n}: {c} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
