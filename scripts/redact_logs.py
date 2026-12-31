"""Redact the secret values of every project's `.env` under ~/dev from the worker logs (var/logs).

    redact_logs.py                 dry run: key names and file counts only
    redact_logs.py --apply         replace each value with [REDACTED:<NAME>] in place
    --logs DIR   log folder (default: this checkout's var/logs)     --dev DIR   projects root (default ~/dev)

Run it where the logs live (the Mac for the Mac's logs). Never prints a value. A file is only rewritten if every line
that was valid JSON before still is, and files in use (touched in the last
2 minutes, or held open by a program) are skipped and named.
"""
import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
from collections import defaultdict
from pathlib import Path

SECRET_KEY = re.compile(r"TOKEN|SECRET|PASS|PWD|API_?KEY|_KEY$|^KEY$|HASH|CREDENTIAL|PRIVATE|SESSION|_ID$", re.I)
# Names the pattern above catches whose value is a file, a time or an address, not a secret.
NOT_SECRET_KEY = re.compile(r"_(FILE|PATH|DIR|MINUTES|IP|PORT)$|PASSIVE", re.I)
# Stock default passwords are ordinary words: replacing them shreds normal text and hides nothing.
DEFAULT_WORDS = {"postgres", "postgresql", "password", "changeme", "minioadmin"}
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
            if len(val) >= MIN_LEN and SECRET_KEY.search(name) and not NOT_SECRET_KEY.search(name) \
                    and val.lower() not in DEFAULT_WORDS and not val.startswith(("http://localhost", "/")):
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


def open_files(logs: Path) -> set[str]:
    """Names of the logs some program holds open: replacing one would send its next lines to a deleted file."""
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    try:
        out = subprocess.run([lsof, "-Fn", "+D", str(logs.resolve())], capture_output=True, text=True, timeout=60).stdout
    except FileNotFoundError:   # no lsof on this machine: the 2-minute rule alone decides
        return set()
    return {Path(line[1:]).name for line in out.splitlines() if line.startswith("n")}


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
    changed = broken = 0
    skipped: list[str] = []
    held = open_files(logs)
    for f in sorted(p for p in logs.iterdir() if p.is_file()):
        st = f.stat()
        in_use = f.name in held or time.time() - st.st_mtime < IN_USE_SECONDS
        text = f.read_bytes().decode("utf-8", "surrogateescape")
        new, hit = redact_text(text, table)
        if in_use:
            skipped.append(f"{f.name} ({'holds ' + ', '.join(sorted(hit)) if hit else 'clean so far'})")
            continue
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
            tmp.write_bytes(new.encode("utf-8", "surrogateescape"))
            shutil.copystat(f, tmp)   # same mode and date, so a recheck doesn't take it for a log in use
            os.replace(tmp, f)
    verb = "redacted" if a.apply else "would redact"
    print(f"{verb} {changed} files; skipped {len(skipped)} in use; {broken} left alone")
    for s in skipped:
        print(f"  skipped, in use: {s}")
    for n, c in sorted(per_name.items(), key=lambda t: -t[1]):
        print(f"  {n}: {c} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
