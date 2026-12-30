"""What an AppleScript / JXA command does (ticket ca72dfe4: split of core/hands.py)."""
from __future__ import annotations      # the osascript / open wrappers run it with macOS's own Python 3.9

import re

_ACTIVE_SCRIPT = re.compile(r"\btell\b|\bactivate\b|\bapplication\b|\bdo shell script\b|CGEvent|CGWarp|ObjC|\brun script\b|"
                            r"\bload script\b|\bkeystroke\b|\bkey code\b|\bopen location\b", re.I)


def script_controls(script: str) -> bool:
    """Can this AppleScript / JXA touch windows, apps, pointer or keys? (volume, clipboard, notifications can't)"""
    return bool(_ACTIVE_SCRIPT.search(script))

