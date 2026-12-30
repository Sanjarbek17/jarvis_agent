#!/usr/bin/env python3
"""Watches for Sanjar's real mouse, trackpad and keyboard input and stops whatever controls the Mac (core/hands.py,
ticket 1f6f9959). Started when needed, one at a time, leaves when no job is left. Reads only an event's kind, whether
it moved, and which program made it; never keys or text."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core import hands  # noqa: E402

TIDY_EVERY = 5.0
# mouse buttons and moves, drags, keys and modifiers, scroll, other buttons, trackpad gestures (29-34 have no name in
# Quartz). Not: window-server notices (13, 14...), which macOS also makes by itself.
INPUT = {1, 2, 3, 4, 5, 6, 7, 10, 11, 12, 22, 25, 26, 27, 29, 30, 31, 32, 33, 34}
MOVED = 5


def is_real(kind: int, pid: int, dx: int = 1, dy: int = 1) -> bool:
    """Made by the hardware (no program's pid), and not an empty move (macOS sends those when windows change)."""
    return pid == 0 and kind in INPUT and (kind != MOVED or bool(dx or dy))


def main() -> None:
    with hands.watcher_lock() as mine:
        if not mine:
            return
        (hands.DIR / "watcher.json").unlink(missing_ok=True)
        import Quartz as Q
        if not Q.CGPreflightListenEventAccess():          # only looks, never asks: nobody may be there to answer
            hands.watcher_says(False, "macOS doesn't allow this program to see input (Accessibility / Input Monitoring)")
            return
        watch = hands.Watch()
        tap = None

        def seen(_proxy, kind, event, _ref):
            try:
                if kind in (Q.kCGEventTapDisabledByTimeout, Q.kCGEventTapDisabledByUserInput):
                    Q.CGEventTapEnable(tap, True)
                    return event
                pid = Q.CGEventGetIntegerValueField(event, Q.kCGEventSourceUnixProcessID)
                if pid:
                    watch.synthetic(pid)
                elif is_real(kind, pid, Q.CGEventGetIntegerValueField(event, Q.kCGMouseEventDeltaX),
                             Q.CGEventGetIntegerValueField(event, Q.kCGMouseEventDeltaY)):
                    watch.touch()
            except Exception as e:
                print(repr(e), file=sys.stderr)
            return event

        first = hands.last_touch()                         # before anything else: is he here now?
        hands._write(hands.DIR / "last_touch", "")
        import os
        os.utime(hands.DIR / "last_touch", (first, first))
        tap = Q.CGEventTapCreate(Q.kCGSessionEventTap, Q.kCGHeadInsertEventTap, Q.kCGEventTapOptionListenOnly,
                                 Q.kCGEventMaskForAllEvents, seen, None)
        if not tap:
            hands.watcher_says(False, "macOS refused the input listener")
            return
        Q.CFRunLoopAddSource(Q.CFRunLoopGetCurrent(), Q.CFMachPortCreateRunLoopSource(None, tap, 0), Q.kCFRunLoopDefaultMode)
        hands.watcher_says(True)
        tidied = 0.0
        while True:
            Q.CFRunLoopRunInMode(Q.kCFRunLoopDefaultMode, 1.0, False)
            if not Q.CGEventTapIsEnabled(tap):
                Q.CGEventTapEnable(tap, True)
            if Q.CGEventTapIsEnabled(tap):                 # not watching = no heartbeat = nobody may control
                hands.beat()
            if time.time() - tidied > TIDY_EVERY:
                tidied = time.time()
                try:
                    if not watch.tidy():
                        return
                except Exception as e:
                    print(repr(e), file=sys.stderr)


if __name__ == "__main__":
    main()
