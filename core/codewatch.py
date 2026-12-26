"""The Mac's standby Jarvis reloads itself when new code lands in its checkout (ticket 20700c09).

Python keeps the code it imported at start. Ticket workers merge into `dev` in this very checkout, but the
standby (launchd com.sanjar.jarvis) went on serving Mac-link jobs with the old modules: f7a453c added the
`windows` job at 22:55 while the standby had loaded its code at 14:54, so the app's Windows button got
"The Mac doesn't know the job 'windows' (older code there?)". Nothing ever restarted it.

Now the standby notes the commit it loaded, checks the checkout every minute, and when `dev` has moved on with
changes to the code it runs (jarvis.py, core/), it waits until it's idle (no Mac task, no link job in flight,
Sanjar not driving the Mac from the app) and stops itself, the same way scripts/restart_when_idle.sh does;
launchd starts it again within seconds with the new code. Ticket workers run detached and aren't touched.

A server's node agent watches its checkout the same way (ticket ce881bd7): it only restarted when a `follow_dev` call
itself moved the checkout and no worker ran at that moment, so on a busy node, or after a worker's own pull, it kept
its old code for days.

Code a server merges reaches this checkout without a timer: when a ticket finishes there, the server tells the Mac
over the link to fast-forward its `dev` (core/macjobs.py `follow_dev`, ticket 3e3f28dd), and the Mac catches up once
whenever its link connects. This module only watches the local checkout.
"""
import asyncio
import contextlib
import logging
import os
import signal
import subprocess
from pathlib import Path
from typing import Callable

from . import gitsync
from .config import HERE

log = logging.getLogger("jarvis.codewatch")

CHECK_EVERY = 60           # seconds between looks at the checkout
IDLE_EVERY = 2             # once a reload is pending: look for an idle moment this often, so Namangan's polls
                           # (a link job every ~3 s) can't keep pushing the reload back
FOLLOW = "dev"             # where finished work collects (CLAUDE.md); a worker's own branch is never loaded
RUNTIME = ("jarvis.py", "core")   # what the running process imported; scripts/ run fresh each time anyway


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=30)
    return r.stdout.strip() if r.returncode == 0 else ""


def head(repo: Path = HERE) -> tuple[str, str]:
    """(commit, branch) the checkout is on now; branch is '' when detached or unknown."""
    return _git(repo, "rev-parse", "HEAD"), _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")


LOADED = head()            # the code this process imported (taken when jarvis.py imports core at start)


def new_code(repo: Path = HERE, loaded: tuple[str, str] = LOADED, runtime: tuple[str, ...] = RUNTIME) -> list[str]:
    """The runtime files that changed since this process loaded its code, if the checkout is now on a finished
    `dev` (or the branch it started on) commit. [] = nothing to reload (yet)."""
    old, start_branch = loaded
    commit, branch = head(repo)
    if not old or not commit or commit == old or branch not in {FOLLOW, start_branch} - {""}:
        return []        # same code, unknown, or a worker has the checkout on its own branch for now
    if gitsync.git_busy(repo):
        return []
    changed = _git(repo, "diff", "--name-only", old, commit, "--", *runtime)
    return [p for p in changed.splitlines() if p.endswith(".py")]


async def reload_when_new_code(busy: Callable[[], bool], repo: Path = HERE, loaded: tuple[str, str] = LOADED,
                               every: float = CHECK_EVERY, stop: Callable[[], None] | None = None,
                               idle_every: float = IDLE_EVERY, runtime: tuple[str, ...] = RUNTIME) -> None:
    """Runs beside the standby: once the checkout's code is newer than ours and nothing is in flight, stop this
    process (SIGTERM, as restart_when_idle.sh does) so launchd starts the new code."""
    noted = ""
    while True:
        await asyncio.sleep(idle_every if noted else every)
        try:
            changed = await asyncio.to_thread(new_code, repo, loaded, runtime)
        except Exception:
            log.exception("codewatch: checking the checkout failed")
            continue
        if not changed:
            continue
        commit = (await asyncio.to_thread(head, repo))[0]
        if busy():
            if noted != commit:
                noted = commit
                log.info("codewatch: new code (%s: %s); reloading once idle",
                         commit[:8], ", ".join(changed[:5]))
            continue
        log.warning("codewatch: this process runs %s but the checkout has %s (%s); restarting to load it",
                    loaded[0][:8], commit[:8], ", ".join(changed[:5]))
        with contextlib.suppress(Exception):
            from . import cluster
            cluster.note_restart_reason(f"loading new code ({commit[:8]})")
            cluster.LAST_START.write_text(loaded[0])   # the version this process runs: the next start lists what came after it
        (stop or (lambda: os.kill(os.getpid(), signal.SIGTERM)))()
        return
