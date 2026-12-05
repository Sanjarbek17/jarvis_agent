"""The Mac's standby Jarvis reloads itself when new code lands in its checkout (ticket 20700c09).

Python keeps the code it imported at start. Ticket workers merge into `dev` in this very checkout, but the
standby (launchd com.sanjar.jarvis) went on serving Mac-link jobs with the old modules: f7a453c added the
`windows` job at 22:55 while the standby had loaded its code at 14:54, so the app's Windows button got
"The Mac doesn't know the job 'windows' (older code there?)". Nothing ever restarted it.

Now the standby notes the commit it loaded, checks the checkout every minute, and when `dev` has moved on with
changes to the code it runs (jarvis.py, core/), it waits until it's idle (no Mac task, no link job in flight,
Sanjar not driving the Mac from the app) and stops itself, the same way scripts/restart_when_idle.sh does;
launchd starts it again within seconds with the new code. Ticket workers run detached and aren't touched.

While a server is primary, the work it finishes lands on GitHub's `dev` and on the other servers, never in the Mac's
checkout (gitsync only syncs REMOTE_NODES), so the standby only saw it when someone pulled by hand: 691e63e1 reached
origin/dev at 12:40 and the Mac at 13:47 (ticket d84d61dd). So each minute the standby first brings its checkout up to
origin/dev (gitsync.sync_dev_local: ff-only, skipped when the checkout is off `dev`, mid-merge, has uncommitted
changes or has diverged), then the reload check above sees the new code.
"""
import asyncio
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
FOLLOW = "dev"             # where finished work collects (CLAUDE.md); a worker's own branch is never followed
RUNTIME = ("jarvis.py", "core")   # what the running process imported; scripts/ run fresh each time anyway


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=30)
    return r.stdout.strip() if r.returncode == 0 else ""


def head(repo: Path = HERE) -> tuple[str, str]:
    """(commit, branch) the checkout is on now; branch is '' when detached or unknown."""
    return _git(repo, "rev-parse", "HEAD"), _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")


LOADED = head()            # the code this process imported (taken when jarvis.py imports core at start)


def _git_busy(repo: Path) -> bool:
    """A merge, rebase or other git command is half done: the files on disk aren't a finished commit yet."""
    gitdir = Path(_git(repo, "rev-parse", "--absolute-git-dir") or repo / ".git")
    return any((gitdir / n).exists() for n in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
                                                "rebase-merge", "rebase-apply", "index.lock"))


def new_code(repo: Path = HERE, loaded: tuple[str, str] = LOADED) -> list[str]:
    """The runtime files that changed since this process loaded its code, if the checkout is now on a finished
    `dev` (or the branch it started on) commit. [] = nothing to reload (yet)."""
    old, start_branch = loaded
    commit, branch = head(repo)
    if not old or not commit or commit == old or branch not in {FOLLOW, start_branch} - {""}:
        return []        # same code, unknown, or a worker has the checkout on its own branch for now
    if _git_busy(repo):
        return []
    changed = _git(repo, "diff", "--name-only", old, commit, "--", *RUNTIME)
    return [p for p in changed.splitlines() if p.endswith(".py")]


def follow_origin(repo: Path = HERE) -> str:
    """Fast-forward the checkout to origin/dev when it sits on a clean, finished `dev`. Returns gitsync's status
    ('pulled', 'up_to_date', 'dirty_skipped', 'diverged'...), or why it didn't try."""
    if head(repo)[1] != FOLLOW:
        return "not_on_dev"            # a worker has the checkout on its own branch: leave it alone
    if _git_busy(repo):
        return "git_busy"              # a worker is merging right now
    return gitsync.sync_dev_local(repo).get("status", "")


async def reload_when_new_code(busy: Callable[[], bool], repo: Path = HERE, loaded: tuple[str, str] = LOADED,
                               every: float = CHECK_EVERY, stop: Callable[[], None] | None = None,
                               idle_every: float = IDLE_EVERY, follow: bool = True) -> None:
    """Runs beside the standby: once the checkout's code is newer than ours and nothing is in flight, stop this
    process (SIGTERM, as restart_when_idle.sh does) so launchd starts the new code."""
    noted = followed = ""
    while True:
        await asyncio.sleep(idle_every if noted else every)
        if follow and not noted:       # the minute look (not the quick idle ones): pick up what the primary merged
            try:
                status = await asyncio.to_thread(follow_origin, repo)
                if status != followed and status not in ("up_to_date", "not_on_dev") or status == "pulled":
                    log.info("codewatch: following origin/dev: %s", status)
                followed = status
            except Exception:
                log.exception("codewatch: following origin/dev failed")
        try:
            changed = await asyncio.to_thread(new_code, repo, loaded)
        except Exception:
            log.exception("codewatch: checking the checkout failed")
            continue
        if not changed:
            continue
        commit = (await asyncio.to_thread(head, repo))[0]
        if busy():
            if noted != commit:
                noted = commit
                log.info("codewatch: new code (%s: %s); reloading once the Mac is idle",
                         commit[:8], ", ".join(changed[:5]))
            continue
        log.warning("codewatch: the standby runs %s but the checkout has %s (%s); restarting to load it",
                    loaded[0][:8], commit[:8], ", ".join(changed[:5]))
        (stop or (lambda: os.kill(os.getpid(), signal.SIGTERM)))()
        return
