#!/usr/bin/env python3
"""`osascript` and `open` as a Jarvis worker gets them (scripts/hands_bin, first in its PATH): asks core/hands.py, then
becomes the real program (ticket 1f6f9959)."""
from __future__ import annotations      # macOS's own Python 3.9 runs it

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core import hands  # noqa: E402

REAL = {"osascript": "/usr/bin/osascript", "open": "/usr/bin/open"}


def osascript_text(args: list[str]) -> str | None:
    """The script about to run; None = can't tell (from stdin, compiled), so treated as control."""
    parts = [args[i + 1] for i, a in enumerate(args[:-1]) if a == "-e"]
    if parts:
        return "\n".join(parts)
    skip = False
    for a in args:
        if skip:
            skip = False
        elif a in ("-l", "-s"):
            skip = True
        elif not a.startswith("-"):
            try:
                return Path(a).read_text()
            except (OSError, UnicodeDecodeError):
                return None
    return None


def plan(name: str, args: list[str]) -> list[str]:
    """The real program's arguments. Raises hands.Refused if this job may not control the Mac now."""
    key = hands.session()
    if name == "osascript":
        text = osascript_text(args)
        if text is None or hands.script_controls(text):
            hands.begin(key)
        return args
    if why := hands.stopped(key):
        raise hands.Refused(hands.STOPPED_TEXT if why == "touch" else hands.ENDED_TEXT)
    if hands.owner_of(key) == "mac":
        hands.begin(key)                       # a Mac task's whole job is his screen
    elif hands.in_use(hands.quiet_needed(key)) and "-g" not in args and "--background" not in args:
        return ["-g", *args]                   # he's working: it may start, but not jump in front of him
    return args


def main() -> None:
    name, args = sys.argv[1], sys.argv[2:]
    try:
        args = plan(name, args)
    except hands.Refused as e:
        print(e, file=sys.stderr)
        sys.exit(hands.EXIT)
    os.execv(REAL[name], [name, *args])


if __name__ == "__main__":
    main()
