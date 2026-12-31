"""Redact the secret values of every project's `.env` under ~/dev from the worker logs (var/logs).

    redact_logs.py                 dry run: key names and file counts only
    redact_logs.py --apply         replace each value with [REDACTED:<NAME>] in place
    --logs DIR   log folder (default: this checkout's var/logs)     --dev DIR   projects root (default ~/dev)

Run it where the logs live (the Mac for the Mac's logs). Never prints a value. A file is only rewritten if every line
that was valid JSON before still is, and files in use (touched in the last
2 minutes, or held open by a program) are skipped and named.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core.secretmask import (MIN_LEN, NOT_SECRET_KEY, SECRET_KEY, env_files, redact_text,  # noqa: E402,F401
                             secrets_from, variants)

IN_USE_SECONDS = 120


def valid_json_lines(text: str) -> int:
    n = 0
    for line in text.splitlines():
        try:
            json.loads(line)
            n += 1
        except ValueError:
            pass
    return n


def open_files(logs: Path) -> set[str]:
    """Names of the logs some program holds open: replacing one would send its next lines to a deleted file."""
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    try:
        out = subprocess.run([lsof, "-Fn", "+D", str(logs.resolve())], capture_output=True, text=True, timeout=60).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):   # no lsof, or too slow: the 2-minute rule alone decides
        return set()
    return {Path(line[1:]).name for line in out.splitlines() if line.startswith("n")}


def build_table(secrets: dict[str, str]) -> list[tuple[str, str]]:
    """[(text to find, NAME)], longest first."""
    return sorted(((v, n) for val, n in secrets.items() for v in variants(val)), key=lambda t: -len(t[0]))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--logs", default=str(Path(__file__).resolve().parent.parent / "var" / "logs"))
    ap.add_argument("--dev", default="~/dev")
    a = ap.parse_args(argv)
    logs = Path(a.logs)
    secrets = secrets_from(Path(a.dev))
    table = build_table(secrets)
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
