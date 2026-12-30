"""Hands off when Sanjar touches the Mac (ticket 1f6f9959; split into a package in ticket ca72dfe4).

Sanjar: "if i touch my mac whatever it is it should stop controlling my mac". This is the one place every path that
controls the Mac goes through. Root cause it fixes: nothing that controls the Mac ever looked at his real input.

- sessions.py: who controls the Mac (one worker, one Mac task, one app remote control), and whether it was stopped.
- procs.py: finding a session's processes and stopping them.
- watch.py: the watcher (scripts/hands_watch.py has the event tap), the `begin()` / `check()` gate, `last_touch()`.
- script.py: whether an AppleScript can touch windows, apps, pointer or keys.

Everything is re-exported here, so callers keep writing `hands.begin()`. `DIR` and `IS_MAC` are read live from
`sessions` (tests patch them there). Only the standard library here; the watcher alone needs Quartz.
"""
from __future__ import annotations      # the osascript / open wrappers run it with macOS's own Python 3.9

from . import procs, script, sessions, watch
from .procs import (Proc, chain, control_pids, descendants, kill, kill_control, session_of, snapshot, stop_owner,
                    visible_browser)
from .script import script_controls
from .sessions import (AUTOMATION, BIN, BLIND_TEXT, BUSY_TEXT, ENDED_TEXT, EXIT, HEARTBEAT_MAX, HERE, KILL_AFTER, QUIET,
                       QUIET_OTHERS, STOPPED_TEXT, Refused, owner_of, quiet_needed, refuse_if_stopped, register,
                       registered, session, all_sessions, stop_session, stopped, told, write_atomic)
from .watch import (Watch, beat, begin, check, env, in_use, last_touch, reset_last_touch, watcher_lock, watcher_says)


def __getattr__(name: str):
    if name in ("DIR", "IS_MAC"):
        return getattr(sessions, name)
    raise AttributeError(name)
