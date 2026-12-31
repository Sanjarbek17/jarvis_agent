"""Runner loop: picks tickets marked "Queued" in the Jarvis column of each project's Notion
board and runs a Claude Code worker for each.

One ticket at a time per project (they'd edit the same files); how many projects at once is decided by free RAM (core/ramguard.py)
at once. Each project keeps its own Claude session, so it remembers earlier tasks there.
Steps go to the ticket live; Done / Failed / Needs me go to Sanjar via `notify`.
"""
import asyncio
import contextlib
import json
import logging
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable

from .paths import VAR
from . import accounts, autoanswer, claudecli, autoreview, board, employees, folderlinks, gitsync, hands, hookset, grants, localboard, logmask, maclink, origin, parkwork, procid, ramguard, remote, reports, restartwait, reviewlog, serverdocs, showfirst, tgfmt, tickettext, usagewatch, workerscope, workerview
from .brain import BRAIN_MODEL   # workers run on the same model as the Jarvis brain (Opus)
from .board import Ticket
from . import config
from .config import (NOT_DONE, DEV, rules_text, adhd_text, GIT_FLOW, HERE, IS_MAC, LOGS, never_do, NODE_NAME, POLL_SECONDS,
                     PROJECTS, REMOTE_HOSTS, SHOTS, STATE, TEST_ISOLATION_RULE, node_home, node_ram_gb,
                     project_deploy_allowed, project_dirs, project_host, project_stopped, projects_version,
                     reload_projects, remote_hosts, AGY_CLI, AGY_WORKER_MODEL, JARVIS_ENGINE,
                     format_model_name)

log = logging.getLogger("jarvis.runner")
SESSIONS = STATE / "sessions.json"
MAX_PER_PROJECT = 3   # workers on one project at once (projects.json "max_workers" overrides); RAM still caps the total


def project_cap(project: str) -> int:
    from .config import PROJECTS
    reload_projects()
    try:
        return max(1, int(PROJECTS.get(project, {}).get("max_workers", MAX_PER_PROJECT)))
    except (TypeError, ValueError):
        return MAX_PER_PROJECT


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60)


git_root = gitsync.git_root


def can_parallel(project: str) -> bool:
    """A second worker needs its own copy of the code: only projects whose main folder is a git repo."""
    return git_root(project_dirs(project)[0]) is not None


def add_worktree(repo: Path, ref: str) -> Path:
    """A worktree of `repo` for one ticket, on branch ticket-<ref> made from dev (ticket e60b042f)."""
    path = repo.parent / f"{repo.name}-wt-{ref}"
    if (path / ".git").exists():
        return path
    branch = f"ticket-{ref}"
    has = lambda b: _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{b}").returncode == 0  # noqa: E731
    base = "dev" if has("dev") else "HEAD"
    if (base == "dev"
            and _git(repo, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/dev").returncode == 0
            and _git(repo, "merge-base", "--is-ancestor", "refs/heads/dev", "refs/remotes/origin/dev").returncode == 0):
        base = "origin/dev"
    args = (["worktree", "add", str(path), branch] if has(branch)
            else ["worktree", "add", "-b", branch, str(path), base])
    r = _git(repo, *args)
    if r.returncode != 0:
        raise RuntimeError(f"git worktree add failed in {repo}: {r.stderr.strip()[:300]}")
    return path


def remove_worktree(repo: Path, path: Path, ref: str) -> str:
    """After the worker: its worktree goes unless it holds uncommitted work, its branch only if merged.
    Returns why something was kept ('' = all gone)."""
    if not path.exists():
        return ""
    r = _git(repo, "worktree", "remove", str(path))
    if r.returncode != 0:
        return f"its worktree {path} was kept ({r.stderr.strip()[:160]})"
    branch = f"ticket-{ref}"
    # "merged" means merged into dev (plain -d asks about whatever the main checkout has checked out)
    base = "dev" if _git(repo, "rev-parse", "--verify", "--quiet", "refs/heads/dev").returncode == 0 else "HEAD"
    merged = _git(repo, "branch", "--merged", base, "--format=%(refname:short)").stdout.split()
    if branch in merged:
        _git(repo, "branch", "-D", branch)
    return ""
NEEDS_ME = "NEEDS ME:"
MAX_CONTINUES = 3            # resume a worker this many times if its background work was cut off
BG_AFTER_RESULT = 10 * 60    # the claude CLI keeps a worker alive after its final answer while background work
                             # runs (and wakes it when that ends); past this, the ticket is over: stop it (ac668ebe)
SWEEP_EVERY = 30 * 60        # how often to look for tickets stuck In Progress
STUCK_AFTER = 2 * 3600       # In Progress this long with no live worker = stuck
WORKER_STALL_SECONDS = 25 * 60   # zero worker log output this long = stalled; terminate & recover
STALL_KILL_GRACE = 5.0           # seconds after SIGTERM before escalating to SIGKILL
MAX_STALL_RECOVERIES = 2         # auto-requeue stalled workers this many times before failing
STALL_RETRY_GAP = 30             # seconds before re-picking an auto-recovered stalled ticket
TRACK_EVERY = 30                 # how often runner_status.json refreshes live worker health
ORPHAN_CHECK_EVERY = 5 * 60      # how often to sweep for Working tickets whose worker vanished
ORPHAN_WORKING_AFTER = 3 * 60    # grace period before an unowned Working ticket is recovered
START_GAP = 30                # seconds between starting workers: let the last one grow before measuring
RUNNER_STATUS = STATE / "runner_status.json"
STALL_RECOVERIES = STATE / "stall_recoveries.json"   # ref -> {count, step, at, idle_s}
# Workers push to GitHub over HTTPS with gh's login: after a restart the launchd-started Jarvis has no
# ssh key in its agent, so `git push` to git@github.com failed (2026-11-04). Only workers get this, via
# the environment; Sanjar's own git config is untouched.
_GH_BIN = shutil.which("gh") or "/opt/homebrew/bin/gh"
GIT_ENV = {"GIT_CONFIG_COUNT": "3",
           "GIT_CONFIG_KEY_0": "url.https://github.com/.insteadOf", "GIT_CONFIG_VALUE_0": "git@github.com:",
           "GIT_CONFIG_KEY_1": "credential.https://github.com.helper", "GIT_CONFIG_VALUE_1": "",
           "GIT_CONFIG_KEY_2": "credential.https://github.com.helper",
           "GIT_CONFIG_VALUE_2": f"!{_GH_BIN} auth git-credential"}  # why tickets wait (for Jarvis to show)
PENDING = STATE / "pending_results.json"      # board writes that failed (e.g. GitHub rate limit); retried
REQUEUED = STATE / "requeued_after_restart.json"   # ref -> times put back in the queue after a restart
WRITE_TRIES = (0, 10, 30)                     # seconds to wait before each try of a board write
MAX_REQUEUES = 2
# a worker that never started cost nothing, so it may try more servers than a restart-killed one
MAX_START_REQUEUES = MAX_REQUEUES * 3
FROM_SANJAR = STATE / "from_sanjar.json"      # refs of tickets he asked for himself (Telegram / call)
HEARTBEAT = STATE / "runner_heartbeat"        # touched every runner loop; scripts/watchdog.sh watches it
RESTART_PENDING = VAR / "restart_pending"   # restart_when_idle.sh is waiting: start no new workers
REQUEUE_AFTER = STATE / "requeue_after.json"   # {"ref": [refs]}: queue those again once "ref" has started
HANDOFFS_FILED = STATE / "handoffs_filed.json"   # ticket ref -> handoff lines already filed (a rerun doesn't file them twice)
AUTO_ANSWERS = STATE / "auto_answers.json"   # ticket ref -> how many questions Jarvis answered itself
# Sanjar's clarifications to a ticket whose worker is already running (ticket 17b03909): its prompt was built
# before them, so the runner hands them over when the worker's turn ends, in the same session.
RESTART_TICKETS = STATE / restartwait.FILE_NAME   # ref -> state of the restart its worker scheduled (ticket 68ca829b)
ADDED = STATE / "added_to_tickets.json"     # ref -> [his added words, oldest first]
STUCK_TOLD = STATE / "stuck_told.json"   # ticket ref -> when Sanjar was last told it's stuck
# A failure whose cause passes by itself (ticket 01bca363: a failed ticket sat on the board for hours because
# only the chat brain could re-queue it, and it may just say nothing): queued again by the runner itself,
# up to MAX_RETRIES times, the next start at least RETRY_GAP later. Any other failure is told to Sanjar at once.
RETRIED = STATE / "auto_retried.json"     # ref -> times its failure was queued again by itself
MAX_RETRIES = 2
RETRY_GAP = 5 * 60
LOOP_CUT_OFF = "loop step cut off with work still running"
_PASSING = (
    ("its builder-critic loop step was closed with work still running", re.compile(re.escape(LOOP_CUT_OFF), re.I)),
    ("Jarvis restarted or the worker was killed", re.compile(
        r"Worker exited with code (-\d+|130|137|143)\b|terminated by signal|\bSIGTERM\b|\bSIGKILL\b", re.I)),
    ("the worker's engine was interrupted", re.compile(r"engine error: interrupted", re.I)),
    ("the Claude API was overloaded or rate limited", re.compile(
        r"API Error:? *(5\d\d|429)|overloaded_error|\boverloaded\b|rate[_ ]limit(ed|_error)?\b|too many requests"
        r"|internal server error|service unavailable|bad gateway|gateway time-?out", re.I)),
    ("the network was down", re.compile(
        r"connection (error|refused|reset|timed out|closed)|ECONNRESET|ECONNREFUSED|ETIMEDOUT|ENOTFOUND|EAI_AGAIN"
        r"|socket hang up|fetch failed|request timed out|network is unreachable|could not resolve host"
        r"|temporary failure in name resolution|name or service not known|no route to host"
        r"|ssh: connect to host|Connection closed by remote host|kex_exchange_identification", re.I)),
)
# Claude usage limit (ticket d23f4461): a worker stopped by it isn't Failed; it goes back to Queued and
# continues once the limit resets. {"until": epoch, "refs": [paused refs], "told": epoch}
USAGE_LIMIT = STATE / "usage_limit.json"
WORKERS = STATE / "workers.json"   # ref -> {pid, project, log, attempt}: live workers, adopted after a restart
ONLINE_HOST = ("api.anthropic.com", 443)
# workers can't open pages in Sanjar's real Chrome with `open` (30 tabs were left open, ticket 3a61de45)
WORKER_SETTINGS = hookset.SETTINGS
REAL_CHROME = HERE / "scripts" / "real_chrome.py"


async def close_chrome_of(owner: str, older_than: float = -1) -> None:
    """Close the real-Chrome windows opened through scripts/real_chrome.py by this owner (a ticket ref, "mac"),
    all of them or those older than `older_than` seconds ("" = every owner)."""
    with contextlib.suppress(Exception):
        args = ["sweep", "--owner", owner, "--older-than", str(older_than)] if older_than >= 0 else ["close", "--owner", owner]
        proc = await asyncio.create_subprocess_exec(str(HERE / ".venv/bin/python"), str(REAL_CHROME), *args,
                                                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(proc.wait(), 60)   # workers need it; no new worker starts while it's unreachable
LIMIT_MARGIN = 120           # start again this long after the announced reset
PROBE_EVERY = 10 * 60        # while held for the limit, read the live usage this often (an early reset ends the hold)
GEMINI_CHECK_EVERY = 5 * 60   # Claude at 80%: look for an Antigravity account with free usage this often (b9f896e7)
LIMIT_FALLBACK = 30 * 60     # no reset time known: try again after this long
_LIMIT_TEXT = accounts.LIMIT_TEXT
# a "done" result whose ending says it is waiting on Sanjar (a merge, approval, decision...)
_BLOCKED = re.compile(
    # a wait is a future step needed from Sanjar ("once you merge", "after Sanjar approves"), not a past
    # or neutral "all tests pass after the merge" (ticket 1accde2c)
    r"(once|after|when|until)\b[^.\n]{0,60}\b(you|your|sanjar)\b[^.\n]{0,60}\b(merg\w*|approv\w*|push(ed)? to main|decide|confirm|choose|answer|reply)"
    r"|waiting (on|for) (you|your|sanjar|a merge|the merge|approval|a decision)"
    r"|blocked (on|by|until)|needs? your (approval|decision|ok|go-ahead|answer|input)"
    r"|(can'?t|cannot) (continue|proceed|go on) (until|without)", re.I)


# a "NEEDS ME:" line whose text says nothing is needed ("NEEDS ME: nothing", "none - all done"): not a question
_NOTHING_NEEDED = re.compile(
    r"^\W*((nothing|none|n/?a)\W*($|[-–—:,.]\s*\w[^?]*$)|no(thing)?\b[^.\n]{0,30}\b(needed|required|waiting|pending)"
    r"|nothing (is |else )?(is )?(needed|required|waiting|pending|to (decide|do|approve|answer))"
    r"|no (decision|action|answer|input|approval|question)s? (is |are )?(needed|required|pending))", re.I)


def needs_me_question(last_line: str) -> str:
    """The question of a final `NEEDS ME: ...` line; empty when the line only says nothing is needed
    (ticket c0693d28: a finished ticket went to Needs me with "Nothing is waiting on Sanjar")."""
    q = last_line.split(":", 1)[1].strip() if ":" in last_line else ""
    if not q or _NOTHING_NEEDED.search(q) or re.search(r"\bnothing\b[^?\n]{0,40}\b(waiting|needed|pending)\b", q, re.I) and "?" not in q:
        return ""
    return q


def blocked_question(result: str) -> str:
    """If a finished worker's last lines say it's waiting on Sanjar but it didn't use NEEDS ME,
    return a question for him built from those lines; empty string if it isn't blocked."""
    # quoted words ("... when you're ready") and sentences about this check itself ("the runner read
    # that as waiting on you") are reports, not a wait: they bounced ticket 8bea031c back twice
    tail = re.sub(r'"[^"\n]{0,200}"|“[^”\n]{0,200}”', '""', result.strip()[-700:])
    if not _BLOCKED.search(tail):
        return ""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", tail) if s.strip()]
    # merging into dev is the worker's own job, never something to wait on Sanjar for
    hits = [s for s in sentences if _BLOCKED.search(s) and not re.search(r"\bdev\b|\brunner\b|by mistake", s, re.I)]
    if not hits:
        return ""
    return ("Blocked, waiting on you: " + " ".join(hits[-2:]))[:600]

def unmet_done_when(result: str) -> str:
    """The item a worker says it did not finish or could not check ("NOT DONE: <item>" as its last line), or "".
    Such a ticket must not close as Done: its done_when (or a later addition from Sanjar) is not met (ticket f8241bf7:
    a follow-up run changed no code, listed the missing Tester comparison as a warning, and still closed Done)."""
    lines = (result or "").strip().splitlines()
    if lines and lines[-1].strip().upper().startswith(NOT_DONE):
        return lines[-1].strip()[len(NOT_DONE):].strip() or "an item of its done_when"
    return ""

# notify(ticket, kind, text, photos) — kind is "done", "failed" or "needs_me"
Notify = Callable[[Ticket, str, str, list[Path]], Awaitable[None]]


def keep_real_result(prev: str, new: str) -> str:
    """A worker that already gave its final summary can be woken again (a stopped wait loop, a background
    task ending) and answer with a short note like "the summary above stands". That note must not replace
    the real summary Sanjar needs (ticket 8cf1da37: Bot Factory 69a3bcda). Keep the earlier summary and put
    the later short note after it; a later NEEDS ME line stays the last line."""
    prev, new = (prev or "").strip(), (new or "").strip()
    if not prev or not new or len(new) >= len(prev) * 0.6:
        return new
    if new.splitlines()[-1].strip().upper().startswith(NEEDS_ME):
        return prev + "\n\n" + new
    return prev + "\n\nLater note: " + new


def passing_cause(result: str) -> str:
    """Why a worker's failure will pass by itself (a restart, an overloaded or rate-limited API, the
    network), or "" for a real failure that needs a look. Only the end of the result is read: that's
    where the error is, while a long worker summary may just mention "network" somewhere."""
    tail = (result or "").strip()[-500:]
    return next((why for why, pat in _PASSING if pat.search(tail)), "")


def _load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def from_sanjar(ref: str) -> bool:
    """Did Sanjar ask for this ticket himself? Then its failures are never kept from him."""
    return ref in _load_json(FROM_SANJAR)


def add_to_ticket(ref: str, text: str) -> None:
    """Keep his addition for the running worker of `ref` (see ADDED)."""
    added = _load_json(ADDED)
    added.setdefault(ref, []).append(text)
    ADDED.write_text(json.dumps(added))


def take_added(ref: str) -> list[str]:
    """His additions for `ref` not yet given to its worker; they count as given from now on."""
    added = _load_json(ADDED)
    got = added.pop(ref, [])
    if got:
        ADDED.write_text(json.dumps(added))
    return got


def added_prompt(added: list[str]) -> str:
    return ("While you were working on this ticket, Sanjar added to it (it's also at the bottom of the ticket's "
            "log):\n" + "\n".join(f"- {a}" for a in added) +
            "\n\nThat is Jarvis's interpretation of what he said, and your instruction; anything marked as assumed is "
            "Jarvis's guess, and his original message is only there to check a misreading. This is more about the "
            "same ticket, not a new one. Check your work against it and change what "
            "it needs (merging into dev again as the rules say), then give a new final summary covering the "
            "whole ticket.")


def _mark_from_sanjar(card: Ticket) -> None:
    note = (card.note or "").lower()
    if any(s in note for s in ("from telegram", "from call", "from a call", "from the app")):
        marks = _load_json(FROM_SANJAR)
        if card.ref not in marks:
            marks[card.ref] = time.time()
            FROM_SANJAR.write_text(json.dumps(marks))


def online(timeout: float = 3) -> bool:
    """Can workers reach their model right now? (ticket 2475b845: a network drop at 03:53 made every new worker
    fail at once)."""
    try:
        socket.create_connection(ONLINE_HOST, timeout=timeout).close()
        return True
    except OSError:
        return False


def _pid_alive(pid: int, check_cmd: bool = True) -> bool:
    if pid <= 0:
        return False
    with contextlib.suppress(ChildProcessError):
        waited, _ = os.waitpid(pid, os.WNOHANG)
        if waited == pid:
            return False
    stat_file = Path(f"/proc/{pid}/stat")
    if stat_file.exists():
        with contextlib.suppress(OSError):
            txt = stat_file.read_text()
            rparen = txt.rfind(")")
            if rparen != -1 and txt[rparen + 2 : rparen + 3] == "Z":
                return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if not check_cmd:
        return True
    try:              # a reused pid isn't our worker: it must still be a claude or agy process
        out = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "stat=,command="], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return True
    if not out:
        return False
    stat, _, cmd = out.partition(" ")
    if "Z" in stat:
        return False
    return "claude" in cmd or "agy" in cmd


class StartFailedOnHost(RuntimeError):
    """The node couldn't be asked to start the worker (SSH/host key/HTTP error): an unpinned ticket goes elsewhere."""


class WorkerProc:
    """A worker running detached from Jarvis (its own session, output straight into its log file), so a Jarvis
    restart no longer kills it (ticket 2475b845). Either our child (proc) or one adopted after a restart (pid)."""

    def __init__(self, pid: int, proc: asyncio.subprocess.Process | None = None, initial_idle: float = 0.0,
                 entry: dict | None = None):
        self.pid, self.proc = pid, proc
        self.entry = entry or {}   # adopted: its workers.json entry, to notice when the pid goes to another process
        self.host = NODE_NAME
        self.end_by = 0.0          # it gave its final answer with background work still running: stop it at this time
        self.ended_late = False    # ...and that happened
        now = time.monotonic()
        self.last_activity = now - max(0.0, initial_idle)
        self.current_step = "starting"
        self.stalled = False
        self.stall_idle_s = 0.0
        self.terminate_at = 0.0
        self.force_killed = False

    @property
    def returncode(self) -> int | None:
        if self.proc is not None:
            return self.proc.returncode
        return None if _pid_alive(self.pid, check_cmd=False) and not procid.reused(self.entry) else 0

    def touch(self, step: str = "") -> None:
        self.last_activity = time.monotonic()
        if step:
            self.set_step(step)

    def set_step(self, step: str) -> None:
        if step and step != self.current_step:
            self.current_step = step

    def kill_grace(self) -> float:
        return STALL_KILL_GRACE

    def terminate(self) -> None:
        if not self.terminate_at:
            self.terminate_at = time.monotonic()
        if procid.reused(self.entry):
            return                 # it's gone and its pid is another process's now
        self._stop_commands()
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.pid, signal.SIGTERM)

    def _stop_commands(self) -> None:
        """Each command a worker runs leads its own process group, so the worker's group doesn't hold them: on the
        Mac they're found by parentage and session, detached ones too (ticket 1f6f9959). Servers have their scope."""
        if not hands.IS_MAC:
            return
        hands.stop_owner("", self.pid, wait=False)       # looks before the worker is gone and its children orphans

    def force_kill(self) -> None:
        self.force_killed = True
        if procid.reused(self.entry):
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.pid, signal.SIGKILL)

    def check_watchdog(self, now: float | None = None) -> str:
        """Check post-result background deadline, inactivity stall, and termination escalation."""
        now = time.monotonic() if now is None else now
        if self.end_by and time.time() > self.end_by and not self.ended_late:
            self.ended_late = True    # its answer is in; only leftover background work keeps it alive
            self.terminate()
            return "ended_late"
        if (WORKER_STALL_SECONDS > 0 and not self.stalled and not self.ended_late
                and not self.terminate_at and (now - self.last_activity) > WORKER_STALL_SECONDS):
            self.stalled = True
            self.stall_idle_s = now - self.last_activity
            self.terminate()
            return "stalled"
        if self.terminate_at:
            elapsed = now - self.terminate_at
            grace = self.kill_grace()
            if not self.force_killed and elapsed > grace:
                self.force_kill()
                return "force_killed"
            if elapsed > grace * 3:
                return "give_up"
        return ""


class RemoteWorkerProc(WorkerProc):
    """Detached worker running on a remote build server (andijon / namangan)."""

    def __init__(self, host: str, ref: str, pid: int, log_path: Path, remote_offset: int = 0,
                 initial_idle: float = 0.0):
        super().__init__(pid, proc=None, initial_idle=initial_idle)
        self.host = host
        self.ref = ref
        self.log_path = log_path
        self.remote_offset = remote_offset
        self._rc: int | None = None
        self.remote_shots: list[str] = []
        self.interrupted = False      # the node agent restarted under it (ticket fe98fc59)

    @property
    def returncode(self) -> int | None:
        return self._rc

    def kill_grace(self) -> float:
        return STALL_KILL_GRACE * 3

    def terminate(self) -> None:
        if not self.terminate_at:
            self.terminate_at = time.monotonic()
        with contextlib.suppress(RuntimeError):
            asyncio.create_task(remote.stop_remote_worker(self.host, self.ref, remove_worktrees=False))

    def force_kill(self) -> None:
        self.force_killed = True
        with contextlib.suppress(RuntimeError):
            asyncio.create_task(remote.stop_remote_worker(self.host, self.ref, remove_worktrees=False))


def _workers() -> dict:
    return _load_json(WORKERS)


def _forget_worker(ref: str, w: dict | None) -> None:
    """Drop a worker we won't follow any more. A worker on another node also has its own entry in that node's
    remote_workers.json; only the runner knows it is no longer wanted, so it must say so there, or the entry
    stays for ever (b51ccdf8 and 94bd0866 stayed for days). Only noted here: the runner loop tells the node, so
    an unreachable one can't hold up the start."""
    host = str((w or {}).get("host") or NODE_NAME)
    if host != NODE_NAME and host in (*_remote_hosts(), "mac"):
        _owe_cleanup(host, ref, int((w or {}).get("pid") or 0))
    _set_worker(ref, None)


# Cleanups another node still owes us an answer to: "host/ref" -> {host, ref, pid, stop, at}. On disk before the call
# and gone only once the node has confirmed it: a node that was unreachable just then, or a Jarvis restart in the
# middle, lost the one call there was, and the entry stayed on that node for ever (ticket ce881bd7).
FORGET = STATE / "forget_workers.json"
FORGET_EVERY = 60
_forgetting: dict[str, asyncio.Task] = {}     # ref -> the call under way, so a new start of the ticket waits for it


def _owe_cleanup(host: str, ref: str, pid: int, stop: bool = False, park: bool = False) -> None:
    _save_owed({**_load_json(FORGET), f"{host}/{ref}": {"host": host, "ref": ref, "pid": pid, "stop": stop,
                                                        "park": park, "at": time.time()}})


def _save_owed(data: dict) -> None:
    try:
        tmp = FORGET.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(FORGET)
    except OSError as e:
        log.warning("couldn't save %s: %s", FORGET.name, e)


def _settle_owed(host: str, ref: str, pid: int | None = None) -> None:
    data = _load_json(FORGET)
    owed = data.get(f"{host}/{ref}")
    if owed and (pid is None or owed.get("pid") == pid):
        data.pop(f"{host}/{ref}")
        _save_owed(data)


async def _release_remote(host: str, ref: str, pid: int, stop: bool, park: bool = False) -> dict:
    """Tell the node we're done with this worker (already noted with _owe_cleanup). Raises when it can't be reached:
    it stays owed then."""
    call = remote.stop_remote_worker if stop else remote.cleanup_remote_worker
    res = await call(host, ref, remove_worktrees=True, pid=pid, park=park)
    if not res.get("ok"):
        raise RuntimeError(res.get("error") or f"{host} refused the cleanup")
    _settle_owed(host, ref, pid)
    return res


async def _pay_owed(in_use: Callable[[str, str], bool] = lambda host, ref: False) -> None:
    """Send the owed cleanups to every node that can be reached now. `in_use(host, ref)`: the ticket is starting or
    running there again, so its worktree is wanted; the start settles what was owed."""
    for key, owed in _load_json(FORGET).items():
        host, ref = owed["host"], owed["ref"]
        if host not in (*_remote_hosts(), "mac"):
            _settle_owed(host, ref)                 # that node was taken out of Jarvis: nobody to tell
            continue
        if not await remote.node_available(host):
            continue
        if in_use(host, ref) or _load_json(FORGET).get(key) != owed:
            continue                                # (checked after the wait, right before the call)
        _forgetting[ref] = asyncio.create_task(
            _release_remote(host, ref, int(owed.get("pid") or 0), bool(owed.get("stop")),
                            bool(owed.get("park"))))
        try:
            await _forgetting[ref]
            log.info("%s: %s dropped its worker entry", ref, host)
        except Exception as e:
            log.warning("%s: cleanup on %s failed, trying again later: %s", ref, host, e)
        finally:
            _forgetting.pop(ref, None)


def _set_worker(ref: str, entry: dict | None) -> None:
    """Remember (or forget) a live worker for adoption after a restart. Only bookkeeping: a failed write (disk
    full) is logged, never raised: it ended the following of a healthy worker on 18 Nov (ticket 9304deae)."""
    data = _workers()
    if entry is None:
        workerscope.stop_if_ended(data.pop(ref, None))     # leftovers of a finished worker end with its scope
    else:
        data[ref] = entry
    try:
        WORKERS.write_text(json.dumps(data))
    except OSError as e:
        log.warning("couldn't save workers.json (%s): %s", ref, e)


def _has_result(path: Path) -> bool:
    try:
        txt = path.read_text(errors="replace").replace('"type": "result"', '"type":"result"').replace('"event": "result"', '"event":"result"')
        return '"type":"result"' in txt or '"event":"result"' in txt
    except OSError:
        return False


def parse_log_line(line: bytes | str) -> dict | None:
    """Decode one worker log line as UTF-8, strip NUL padding, and parse a JSON object."""
    text = line.decode("utf-8", errors="replace") if isinstance(line, (bytes, bytearray)) else line
    text = text.replace("\x00", "").lstrip("\ufeff").strip()
    if not text:
        return None
    try:
        event = json.loads(text)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None


def _update_worker_remote_offset(ref: str, remote_offset: int) -> None:
    data = _workers()
    entry = data.get(ref)
    if not entry or int(entry.get("remote_offset", 0)) == remote_offset:
        return
    entry["remote_offset"] = remote_offset
    try:
        WORKERS.write_text(json.dumps(data))
    except OSError as e:
        log.warning("couldn't save worker offset (%s): %s", ref, e)


async def _poll_for_recover(host: str, ref: str) -> dict:
    """Poll a remote worker during startup recovery, giving the Mac link a brief reconnect window."""
    deadline = time.monotonic() + (15.0 if host == "mac" and maclink.LOCAL_AGENT else 0.0)
    while True:
        try:
            return await remote.poll_remote_worker(host, ref, 0)
        except Exception:
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(2.0)


async def _follow_remote(path: Path, handle: RemoteWorkerProc, replay_until: int = -1):
    """Stream lines from a remote worker via node_agent (HTTPS + SSH fallback), mirroring into local `path`."""
    buf = b""
    if replay_until > 0 and path.exists():
        with path.open("rb") as rf:
            raw_replay = rf.read(replay_until)
        for line in raw_replay.split(b"\n"):
            if line.strip():
                yield line, True

    path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            st = await remote.poll_remote_worker(handle.host, handle.ref, handle.remote_offset)
        except Exception as e:
            log.warning("poll remote worker %s on %s failed: %s", handle.ref, handle.host, e)
            action = handle.check_watchdog()
            if action == "stalled":
                log.warning("%s: remote worker on %s stalled for %.0fs (%s); terminating",
                            handle.ref, handle.host, handle.stall_idle_s, handle.current_step)
            elif action == "give_up":
                log.warning("%s: remote worker on %s did not exit after stop; giving up follow",
                            handle.ref, handle.host)
                handle._rc = 1
                return
            await asyncio.sleep(3.0)
            continue

        handle.remote_shots = list(st.get("shots") or handle.remote_shots)
        chunk_txt = st.get("chunk") or ""
        new_off = int(st.get("next_offset") or handle.remote_offset)
        if chunk_txt:
            raw = chunk_txt.encode(errors="replace")
            with path.open("ab") as lf:
                lf.write(raw)
            handle.remote_offset = new_off
            _update_worker_remote_offset(handle.ref, new_off)
            handle.touch()
            buf += raw
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if line.strip():
                    yield line, False

        if st.get("alive"):
            action = handle.check_watchdog()
            if action == "stalled":
                log.warning("%s: remote worker on %s stalled for %.0fs (%s); terminating",
                            handle.ref, handle.host, handle.stall_idle_s, handle.current_step)
            elif action == "give_up":
                log.warning("%s: remote worker on %s did not exit after stop; giving up follow",
                            handle.ref, handle.host)
                handle._rc = 1
                return
            await asyncio.sleep(2.5)
            continue

        # Worker exited cleanly or unknown: drain tail if any and finish
        if not chunk_txt:
            handle.interrupted = bool(st.get("interrupted"))
            handle._rc = 0 if st.get("known", True) else 1
            if buf.strip():
                yield buf, False
            return
        await asyncio.sleep(0.5)


async def _follow(path: Path, offset: int, handle: WorkerProc, replay_until: int = -1):
    """Lines the worker writes to its log file from `offset` on, until it exits. Yields (line, replayed): replayed
    lines were already handled by the Jarvis before a restart (their steps are on the board already)."""
    buf, pos = b"", offset
    with path.open("rb") as f:
        f.seek(offset)
        while True:
            chunk = f.read(1 << 16)
            if not chunk:
                if handle.returncode is None:
                    action = handle.check_watchdog()
                    if action == "stalled":
                        log.warning("worker pid %s stalled for %.0fs (%s); terminating",
                                    handle.pid, handle.stall_idle_s, handle.current_step)
                    elif action == "give_up":
                        log.warning("worker pid %s did not exit after stop; giving up follow", handle.pid)
                        return
                    await asyncio.sleep(0.5)
                    continue
                chunk = f.read()            # it exited: whatever it wrote last
                if not chunk:
                    if buf.strip():
                        yield buf, False
                    return
            buf += chunk
            if pos + len(buf) > replay_until:
                handle.touch()
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                pos += len(line) + 1
                replayed = pos <= replay_until
                if not replayed:
                    handle.touch()
                yield line, replayed


def _load_sessions() -> dict[str, str]:
    try:
        return json.loads(SESSIONS.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_session(project: str, session_id: str) -> None:
    """Called for every event a worker prints: writes only when the session changes, and a failed write (disk
    full) is logged, never raised, so it can't end the following of a running worker (ticket 9304deae)."""
    sessions = _load_sessions()
    if sessions.get(project) == session_id:
        return
    sessions[project] = session_id
    try:
        SESSIONS.write_text(json.dumps(sessions, indent=2))
    except OSError as e:
        log.warning("couldn't save the session of %s: %s", project, e)


def _drop_ticket_sessions(ref: str) -> None:
    """Remove per-ticket session entries from SESSIONS once a ticket finishes or is stopped cleanly."""
    if not ref:
        return
    sessions = _load_sessions()
    marker = f"#{ref}"
    cleaned = {
        k: v for k, v in sessions.items()
        if not (k.endswith(marker) or f"{marker}:" in k or f"{marker}@" in k)
    }
    if len(cleaned) == len(sessions):
        return
    try:
        SESSIONS.write_text(json.dumps(cleaned, indent=2))
    except OSError as e:
        log.warning("couldn't prune sessions for %s: %s", ref, e)


def _forget_stopped_ticket(ref: str, paused: bool) -> None:
    """A ticket stopped on purpose loses its session, so queueing it again starts over; a paused one keeps it, so
    queueing it again continues the same conversation (ticket 2cb82670)."""
    if not paused:
        _drop_ticket_sessions(ref)


def _ticket_intro(t: Ticket) -> str:
    if t.page_id.startswith("gh:"):          # a GitHub Issues project (core/ghboard.py)
        repo, num = t.page_id.removeprefix("gh:").rsplit("#", 1)
        return f"""Ticket {t.ref} for project {t.project}: GitHub issue #{num} in {repo}: {t.title}
Issue: {t.url}
{f"Latest note on it: {t.note}" if t.note else ""}

First read the whole issue with its comments: `gh issue view {num} -R {repo} --comments`
(scope, acceptance criteria, and any earlier result or answer from Sanjar in the comments). Don't
change its Status field on the GitHub Project, its jarvis:* labels or its open/closed state;
Jarvis does that. Tick acceptance-criteria checkboxes in the issue body only if you verified them.
If this project has its own skill or notes for its board (CLAUDE.md, a <project>-board skill),
follow them, except for the Status/labels part above.
"""
    if localboard.is_local_page(t.page_id):
        board_cli = f"{HERE / '.venv/bin/python'} {HERE / 'scripts/board.py'}"
        return f"""Ticket {t.ref} for project {t.project}, from Sanjar's Jarvis board: {t.title}
{f"Latest note on it: {t.note}" if t.note else ""}

First read the whole ticket: `{board_cli} show {t.ref}` (description, acceptance criteria, sub-tasks,
and any earlier log or answer from Sanjar at the bottom). This board lives on the Mac, not in Notion.
Don't change the ticket's status or Jarvis state; Jarvis does that. To add other tickets or edit this
one's text, see `{board_cli} --help`. If this project has its own skill or notes for working on board
tickets (CLAUDE.md, a <project>-board skill), follow them, but this board replaces any Notion steps in them.
"""
    return f"""Ticket {t.ref} for project {t.project}, from Sanjar's Notion board: {t.title}
Ticket page: {t.url}
{f"Latest note on it: {t.note}" if t.note else ""}

First read the whole ticket page with your Notion tools (description, acceptance criteria,
sub-tasks, and any earlier log or answer from Sanjar at the bottom). Don't change the ticket's
Status or Jarvis columns in Notion; Jarvis does that. If this project has its own skill or
notes for working on board tickets (CLAUDE.md, a <project>-board skill), follow them.
"""


def limit_state() -> dict:
    return _load_json(USAGE_LIMIT) if USAGE_LIMIT.exists() else {}


def limited_until() -> float:
    """Until when new workers wait for the Claude usage limit to reset (0 = not limited)."""
    until = float(limit_state().get("until") or 0)
    return until + LIMIT_MARGIN if until else 0.0


def hit_limit(result: str, is_error: bool, rejected_until: float, engine: str = "") -> float:
    """Did this worker stop because of the usage limit? Returns when it resets (0 = no)."""
    tail = (result or "")[-400:]
    if _LIMIT_TEXT.search(tail) or (rejected_until and (is_error or not tail.strip())):
        if rejected_until:
            return rejected_until
        eff_engine = engine or accounts.active_engine(JARVIS_ENGINE)
        if eff_engine == "antigravity":
            gem = usagewatch.current_status(force=True).get("gemini", {})
            w_rem = gem.get("weekly_remaining")
            w_reset = float(gem.get("weekly_resets_at") or 0.0)
            if w_rem is not None and float(w_rem) <= 0.0 and w_reset > time.time():
                return w_reset
            gem_reset = gem.get("resets_at")
            if gem_reset and float(gem_reset) > time.time():
                return float(gem_reset)
        return time.time() + LIMIT_FALLBACK
    return 0.0


def parallel_note(ref: str, worktrees: list[tuple[Path, Path]]) -> str:
    """What a worker running beside another one on the same project must know (ticket e60b042f)."""
    lines = "\n".join(f"  - {wt} (your copy of {repo})" for repo, wt in worktrees)
    return f"""

Another worker is busy on this project right now, so you work in your own git worktree(s), on branch
`ticket-{ref}` made from dev:
{lines}
Make every change there, never in the main checkouts (the other worker is using them). When you're done:
commit on `ticket-{ref}` and merge it into dev. If dev isn't checked out anywhere (`git worktree list`), run
`git checkout dev` in your worktree, merge, push dev. If dev is checked out in the main checkout and that
checkout is clean (`git -C <main checkout> status --porcelain` prints nothing), merge there instead
(`git -C <main checkout> merge --no-ff ticket-{ref}`) and push. Otherwise another worker is busy with dev:
wait a minute and try again. Jarvis removes your worktree after you finish (it keeps one with uncommitted
work), so don't remove it yourself."""


def _remote_hosts() -> tuple[str, ...]:
    return REMOTE_HOSTS if REMOTE_HOSTS != config.REMOTE_HOSTS else remote_hosts()


def _theater_preview_note(t: Ticket) -> str:
    """Theater tickets must run an isolated Tailscale local preview before any production deploy."""
    if t.project != "Theater":
        return ""
    return (
        "\n- Theater preview before deploy: NEVER deploy Theater changes to production (`hetzner-small`,\n"
        "  `madaniyat.bhgroup.uz`, or theatre servers via `deploy/release.sh`) unless Sanjar explicitly\n"
        "  granted deploy permission for this ticket. After finishing your changes, passing tests, and\n"
        "  merging into `dev` (in `backend/madaniyat_backend` and/or `frontend/Design system pills`), start\n"
        "  or update the local Tailscale preview of BOTH the updated backend and updated frontend on\n"
        f"  whichever server runs this ticket: `{HERE / '.venv/bin/python'} {HERE / 'scripts/theater_preview.py'} start`.\n"
        "  Wait for it to report healthy, verify the frontend `/api/v1/health-check/` proxy works, and\n"
        "  include the `http://<tailscale-ip>:<port>` preview URL (plus the preview login from its output)\n"
        "  in your completion summary so Sanjar can test over Tailscale before approving production deploy."
    )


def _remote_worker_note(t: Ticket, target_host: str) -> str:
    remote_root = str(HERE) if target_host == NODE_NAME else f"{node_home(target_host)}/dev/side_project/projects/jarvis"
    remote_shots = f"{remote_root}/var/shots/{t.ref}"
    ram_gb = node_ram_gb(target_host)
    if t.project == "Theater":
        preview_line = (
            f"- For Theater previews on `{target_host}`, do NOT expose a public `sanjarbek17.uz` domain or deploy to production; "
            f"run `{remote_root}/.venv/bin/python {remote_root}/scripts/theater_preview.py start` after merging into `dev` "
            "and report its `http://<tailscale-ip>:<port>` preview URL and health status."
        )
    else:
        preview_line = (
            f"- If you build or run a web app, frontend preview, or backend API that Sanjar should inspect live or keep hosted continuously on `{target_host}`:\n"
            f'  start or update it with `{remote_root}/.venv/bin/python {remote_root}/scripts/host_service.py start <slug> --cwd <dir> --cmd "<command>" --health <path> --project "{t.project}"` (use `--preview` for temporary previews; picks an isolated port in `8900-8999`, sets up a systemd user unit and an nginx listener on this server\'s Tailscale address), read the skill `{remote_root}/skills/public-domain/SKILL.md`, and give Sanjar the `http://<tailscale-ip>:<port>` URL it prints (field `url`) ONLY after the command exits 0 and you opened it (curl the URL, page works). Sanjar\'s rule: NEVER create a public `<slug>.sanjarbek17.uz` subdomain for a service or preview; add `--public` only if the ticket says Sanjar explicitly asked for one. Report the URL + health in your summary so Sanjar can keep or stop it.'
        )
    return f"""

REMOTE SERVER ENVIRONMENT ({target_host.upper()}):
- You are executing directly on the **{target_host.upper()} Ubuntu build server** ({ram_gb} GB RAM; Python 3.12 + uv, GitHub `dev` access, and installed build tools available — run heavy builds directly without Mac `heavy.py`).
- Synced from GitHub `dev` branch; after testing, merge your ticket branch into `dev` and run `git push origin dev`.
{preview_line}
- Save visual screenshots (headless Chrome/Playwright PNGs) in `{remote_shots}/` so Jarvis downloads and forwards them to Sanjar.
- Never hand off this ticket (or add a follow-up with `--host mac`) to Sanjar's Mac: server project tickets must stay on
  `{target_host}`. If something needed on the server is unreachable or missing (SSH, credentials, or a Mac-only step),
  report what is blocked or end with `{NEEDS_ME}` — never run `board.py edit ... --host mac`."""


def _mac_worker_note(t: Ticket) -> str:
    return f"""

WHERE YOU RUN: on Sanjar's MacBook, for Jarvis, which runs on the {NODE_NAME.capitalize()} server right now (the Mac
is its standby; ticket 757ea014). Mac tools work as usual (Xcode, the Simulator, his real Chrome via real_chrome.py,
scripts/mac.py). board.py, send_file.py and core/asks.py pass your requests to the running Jarvis by themselves.
Don't restart Jarvis on the Mac for this ticket: the Mac's Jarvis is only the standby."""


def _send_file_note(t: Ticket) -> str:
    if t.employee:    # employees never reach Sanjar themselves: the lead forwards what is in the screenshot folder (ticket 5e6b4fcc)
        return ("- You do not send Sanjar anything yourself. Put files for him (an APK, a PDF...) in the ticket's "
                "screenshot folder and name them in your final message; the lead sends them on.\n")
    return (f"- To send Sanjar a file (an APK, a PDF...), run:\n"
            f'  {HERE / ".venv/bin/python"} {HERE / "scripts/send_file.py"} <file> "<caption>"\n')


def _handoff_title(item: str) -> str:
    """First sentence of a handoff, at most 100 characters (a dot inside "v2.1" doesn't end it)."""
    first = re.split(r"[.!?](?:\s|$)", item.strip(), maxsplit=1)[0]
    return first[:100].strip() or item[:100]


FINAL_CHECK = f"""- Before your final summary, make the ONE final check of the ticket against its own words (a small job is yours from start to finish, so this is the only check), with evidence from THIS run: every "Done when"
  item and every later "Sanjar added" / "Sanjar answered" request. Tests you wrote or ran only prove what they test:
  if the ticket asks for something else (a comparison with videos, a Tester pass, a live check, a screenshot), do
  it, or it is not met. A rerun that changes no code is fine only if you show fresh evidence for each item. Never
  list an unmet item as a "⚠️" and still finish as done: if any item is not met or not checked, make the LAST line
  of your final message: {NOT_DONE} <the item>. The ticket then stays open (Failed) instead of closing as Done.
"""


def _worker_prompt(t: Ticket, shots: Path, decisions: str = "") -> str:
    proj_deploy = project_deploy_allowed(t.project)
    rules_block = never_do(
        push_main=grants.allowed(t.ref, grants.PUSH_MAIN),
        deploy=proj_deploy or grants.allowed(t.ref, grants.DEPLOY),
        project=t.project if proj_deploy else "",
    )
    # employees already get this rule in employees.WORKING_WAY: one copy per prompt
    final_check = "" if t.employee else FINAL_CHECK
    return f"""{_ticket_intro(t)}{employees.prompt_block(t.employee, t.project, decisions=decisions) if t.employee else ""}
{tickettext.READING_NOTE}

Sanjar is away from the computer and won't approve anything, so work on your own until it's done.
{rules_block}
{GIT_FLOW}
- Put `{t.ref}` in your branch name and in every commit message (e.g. "... (ticket {t.ref})"): the automatic code review finds your work by it.
- In the commit message of the change that Jarvis itself will run (code in core/, scripts/, jarvis.py...), add one last line `Restart-note: <one plain sentence saying what is different for Sanjar now, no file, ticket or technical names>` (e.g. `Restart-note: project lists are laid out more clearly`). The "Jarvis is back" Telegram message quotes only this line; a commit without it reads as "a few internal fixes".
- The Mac has only 8 GB of RAM and other workers may be running. Wrap heavy commands (Gradle /
  Flutter / Xcode builds, emulators, Docker builds, video renders, big local models) in
  {HERE / "scripts/heavy.py"} <command> so only one runs at a time, and stop what you started
  afterwards (`./gradlew --stop`, close emulators). Don't start sub-agents that each build.
- If you change something visible in a web app, start it (or use the running one) and save a
  screenshot of the result as a PNG in {shots}/ (e.g. with headless Chrome or Playwright).
  Wrap headless browser/screenshot commands, network calls, or anything that could hang in a strict
  timeout (e.g. `timeout 30 ...`) so you never block indefinitely.
- Never stop processes by a broad name or pattern: no `pkill -f`, `killall`, or `ps | grep ... | xargs kill`
  (for chrome, node, python...). This worker's own command line holds this whole text, so such a pattern
  matches and kills YOU (ticket 4738b079 died that way). Stop only the exact PIDs you started yourself,
  and tell any sub-agent you start the same.
- Sanjar's own touch of the Mac stops everything that controls it, for good for this ticket (core/hands.py): a tool
  then answers "STOPPED" (or "NOT DONE" while he is using it). Never work around that. Control the Mac only through
  scripts/mac.py, real_chrome.py, or plain `osascript` / `open`; prefer ways that need no screen at all.
- Never open pages in Sanjar's own Chrome with `open` (it's blocked: they were never closed). Use a headless
  browser; only when a page needs his logins: {HERE / ".venv/bin/python"} {HERE / "scripts/real_chrome.py"} open <url>
  [--profile "Profile 4"], then `real_chrome.py close --window <id>` when done (closed anyway when this ticket ends).
- Never copy or reuse his real Chrome profile's cookies / Login Data / Local State in another browser (blocked too):
  Google signs him out of every account when his session appears in a second browser.
- Never touch ~/Documents, ~/Desktop or ~/Downloads (not even `ls`): macOS asks for permission
  there and the command hangs forever, since nobody is at the Mac to click Allow. If a note or
  memory says to put files there, skip that step and mention it in your summary.
- Never run anything that makes macOS show a password, Touch ID, keychain or permission prompt (sudo, `security`
  keychain reads, Accessibility/Screen Recording/Automation/Full Disk Access, installers, system settings, a first
  access to a protected folder or app) without asking first: nobody is at the Mac to click, so it hangs forever.
  Pick another way if there is one; otherwise stop and end with {NEEDS_ME} <what needs the prompt and why>.
{_send_file_note(t)}{serverdocs.PROMPT_NOTE}{_theater_preview_note(t)}
{TEST_ISOLATION_RULE}
- If you truly can't continue without a decision from Sanjar, stop and make the LAST line of
  your final message: {NEEDS_ME} <one short question>
- NEEDS ME is only for a decision or something only Sanjar can give (a choice, a password, a code). Never
  for a state a program is waiting on (the screen locked, a page still loading, a post not out yet): that
  program asks him itself and takes it back when it's done (core/asks.py; the reel poster does this for
  the screen). Copied into a ticket it goes stale. Say in your summary what is waiting on what.
- Never end your turn while background agents, workflows or background commands you started are
  still running: wait for each to finish (or stop it on purpose) before your final summary. Your
  ticket is over once you give it: anything still running 10 minutes later is stopped.
- Never keep a watcher or wait loop running for something that happens later (an evening post, a
  reply expected tomorrow): it holds a worker slot. Finish now, and for
  a later check on a board on the Mac add a queued follow-up that waits until then:
  `{HERE / '.venv/bin/python'} {HERE / 'scripts/board.py'} add "<project>" "Check <what>" --text "<what to check and why>" --queue --start-after HH:MM`
  (or "YYYY-MM-DD HH:MM"). Otherwise say in your summary what's still to check and when.
  If the follow-up must wait for another ticket (one still queued or running), use `--after <its ref>`
  instead of a guessed time: it starts as soon as that ticket is Done. Never set `--host mac` or hand off a server
  project's ticket (or follow-up) to the Mac; non-Mac projects always stay on their server.
- The same if your work is done for now but the next step waits on him: a push to main, an
  approval, a choice, a key or account. Never finish quietly and wait — end with {NEEDS_ME} saying
  exactly what he needs to do. (Merging into `dev` is never a reason to wait: do it yourself.)

{rules_text()}
{final_check}
- Narrate as you work, like Claude Code does in a terminal: Sanjar reads your live log. Before each main step
  (and before any long wait or build) write one short plain sentence saying what you are about to do and why
  ("Checking how the log lines are stored, to see where to hook in."). For a long wait say what you are
  waiting for. Give every Bash call a short plain `description` ("Building the Android app"). No secrets in them.
- Finish with a short plain summary for Sanjar's Telegram (it shows no colours or code blocks well):
  first ONE short sentence with the result (shown as the summary), then a blank line, then the
  details as short "- " lines: "✅ ..." for done/added, "⚠️ ..." for not done, pending or a problem
  (they are folded under "Details"). Which files, whether tests pass, anything he should know.
  No ```diff or other code blocks, even if an output style asks for them; `backticks` only for
  short refs and file names. Whenever you name a ticket (even your own), give its title with the ref,
  never the bare ref. A NEEDS ME line still goes last.

{adhd_text()}"""


def _step_text(block: dict) -> str:
    """A short human line for one worker tool call."""
    info = block.get("tool_info") or {}
    name = block.get("name", "") or block.get("tool_name", "") or info.get("name", "")
    args = (
        block.get("input")
        or block.get("tool_args")
        or info.get("parameters")
        or info.get("args")
        or {}
    )
    if name in ("Edit", "Write", "MultiEdit", "replace_file_content", "multi_replace_file_content",
                "write_to_file", "edit_file", "write_file", "sed_file"):
        path = args.get("file_path") or args.get("Path") or args.get("path") or ""
        return f"editing {Path(path).name}" if path else "editing files"
    if name in ("Read", "view_file", "read_file"):
        path = args.get("file_path") or args.get("Path") or args.get("path") or ""
        return f"reading {Path(path).name}" if path else "reading files"
    if name in ("Bash", "run_command"):
        cmd = args.get("toolSummary") or args.get("description") or args.get("CommandLine") or args.get("command") or ""
        return f"running: {cmd[:80]}"
    if name in ("Grep", "Glob", "grep_search", "find_by_name"):
        return "searching the code"
    if name in ("TodoWrite", "schedule"):
        return "planning the steps"
    if name == "call_mcp_tool":
        return f"calling {args.get('ToolName', 'mcp tool')}"
    if name in ("search_web", "WebSearch"):
        return "searching the web"
    if name.startswith("browser_"):
        return "browsing web"
    if name in ("invoke_subagent", "define_subagent"):
        return f"calling subagent {args.get('Role') or args.get('TypeName') or ''}".strip()
    return name.removeprefix("mcp__").replace("__", " ")


def _when(ts: float) -> str:
    mins = int((time.time() - ts) // 60)
    return "just now" if mins < 1 else f"{mins} min ago" if mins < 120 else f"{mins // 60} h ago"


def _tool_output(content) -> str:
    if isinstance(content, list):
        content = "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
    return str(content or "")


def worker_log(project: str, ref: str = "") -> Path | None:
    """The worker log for a ticket of this project, or its newest one."""
    if ref:
        path = LOGS / f"{project}-{ref.strip().lower()}.jsonl"
        if path.exists():
            return path
        path2 = LOGS / f"{project}-{ref.strip()}.jsonl"
        return path2 if path2.exists() else None
    logs = sorted(LOGS.glob(f"{project}-*.jsonl"), key=lambda p: p.stat().st_mtime)
    return logs[-1] if logs else None


def last_step(path: Path, tail: int = 200_000) -> tuple[str, float]:
    """The worker's latest step as a short line ("editing Api.kt"), and when its log last changed.
    Reads only the end of the log: they grow to megabytes."""
    try:
        size, mtime = path.stat().st_size, path.stat().st_mtime
        with path.open("rb") as f:
            f.seek(max(0, size - tail))
            lines = f.read().decode(errors="replace").splitlines()
    except OSError:
        return "", 0.0
    for line in reversed(lines):
        e = parse_log_line(line)
        if e is None:
            continue
        # Antigravity format
        if e.get("event") == "result":
            return "finishing up", mtime
        if e.get("event") == "step_update":
            step = e.get("step_update", {})
            stype = step.get("step_type")
            if stype in ("tool", "tool_call"):
                txt = _step_text(step)
                if txt:
                    return " ".join(txt.split()), mtime
            if stype in ("agent_response", "text"):
                delta = (step.get("text") or step.get("text_delta") or "").strip()
                if delta:
                    return "writing: " + " ".join(delta.split())[:80], mtime
        # Claude format
        if e.get("type") == "result":
            return "finishing up", mtime
        if e.get("type") == "assistant":
            for b in reversed(e.get("message", {}).get("content", [])):
                if b.get("type") == "tool_use":
                    return " ".join(_step_text(b).split()), mtime
                if b.get("type") == "text" and b.get("text", "").strip():
                    return "writing: " + " ".join(b["text"].split())[:80], mtime
    return "starting", mtime


def progress_text(path: Path, running: bool, steps: int = 12) -> str:
    """What a worker did and is doing, from its stream-json log: start, last steps, the command
    still running (and its latest output), and the result if it's finished."""
    done_steps, open_calls, last_out, said, result, started = [], {}, "", "", None, None
    for line in path.read_text(errors="replace").splitlines():
        e = parse_log_line(line)
        if e is None:
            continue
        if not started and e.get("timestamp"):
            started = e["timestamp"]

        # Antigravity format
        if isinstance(e.get("event"), str):
            event_type = e.get("event")
            if event_type == "step_update":
                step = e.get("step_update", {})
                stype = step.get("step_type")
                if stype in ("tool", "tool_call"):
                    call_id = str(step.get("step_index", len(done_steps)))
                    step_str = _step_text(step)
                    state = step.get("state")
                    if state == "ACTIVE":
                        open_calls[call_id] = step_str
                        done_steps.append(step_str)
                    elif state == "DONE":
                        open_calls.pop(call_id, None)
                        if not done_steps or done_steps[-1] != step_str:
                            done_steps.append(step_str)
                        out = (step.get("tool_info") or {}).get("output")
                        if out:
                            last_out = _tool_output(out)
                elif stype in ("agent_response", "text"):
                    txt = step.get("text") or step.get("text_delta")
                    if txt and txt.strip():
                        said = (said + " " + txt.strip()).strip() if said else txt.strip()
            elif event_type == "result":
                res = e.get("result", {})
                dur_ms = int(float(res.get("duration_seconds") or 0) * 1000)
                result = {
                    "result": res.get("response") or res.get("error") or "",
                    "is_error": res.get("status") != "SUCCESS",
                    "duration_ms": dur_ms,
                }
            continue

        # Claude format
        kind = e.get("type")
        if kind == "assistant":
            for b in e["message"].get("content", []):
                if b.get("type") == "tool_use":
                    open_calls[b.get("id")] = _step_text(b)
                    done_steps.append(_step_text(b))
                elif b.get("type") == "text" and b.get("text", "").strip():
                    said = b["text"].strip()
                    done_steps.append(workerview.SAID + workerview.say_text(said))
        elif kind == "user":
            for b in e["message"].get("content", []) if isinstance(e["message"].get("content"), list) else []:
                if b.get("type") == "tool_result":
                    open_calls.pop(b.get("tool_use_id"), None)
                    last_out = _tool_output(b.get("content"))
        elif kind == "result":
            result = e
    ticket = path.stem.rsplit("-", 1)[1]
    lines = [f"Worker log for {ticket} ({path.stem.rsplit('-', 1)[0]}): "
             f"{'still running' if running and not result else 'finished' if result else 'stopped (no result)'}, "
             f"last activity {_when(path.stat().st_mtime)}" + (f", started {started[:16].replace('T', ' ')} UTC" if started else "")]
    if result:
        mins = (result.get("duration_ms") or 0) // 60000
        lines.append(f"Result after {mins} min ({'error' if result.get('is_error') else 'ok'}): "
                     f"{(result.get('result') or '')[-1200:]}")
    def plain(s: str) -> str:
        return workerview.say_text(s[len(workerview.SAID):], 600) if s.startswith(workerview.SAID) else workerview.plain_step(s)
    shown = done_steps[-steps:]
    lines.append(f"What it did, in order (last {len(shown)} of {len(done_steps)}; its own words first, tool steps as '  -'):")
    for s in shown:
        lines.append(plain(s) if s.startswith(workerview.SAID) else f"  - {plain(s)}")
    if open_calls and not result:
        lines.append("Right now: " + "; ".join(workerview.plain_step(" ".join(s.split())) for s in open_calls.values()))
    if last_out.strip() and not result:
        from .memory import scrub
        lines.append(f"Latest tool output (end):\n{scrub(last_out.strip()[-1200:])}")
    return "\n".join(lines)


def _adopt_idle(path: Path, adopt: dict) -> float:
    mtimes = [float(adopt.get("remote_mtime") or 0.0)]
    with contextlib.suppress(OSError):
        if path.exists():
            mtimes.append(path.stat().st_mtime)
    latest = max(mtimes)
    if latest <= 0:
        latest = float(adopt.get("started") or 0.0)
    return max(0.0, time.time() - latest) if latest > 0 else 0.0


class Runner:
    from_sanjar = staticmethod(from_sanjar)    # jarvis.notify calls runner.from_sanjar (crashed at 03:59, 2475b845)

    def __init__(self, notify: Notify):
        self.notify = notify
        # all keyed by ticket ref: several workers may run on one project at once (ticket e60b042f)
        self.running: dict[str, asyncio.Task] = {}      # ref -> worker task
        self.project_of: dict[str, str] = {}            # ref -> its project (set when the task starts)
        self.procs: dict[str, WorkerProc] = {}
        self.current: dict[str, Ticket] = {}            # ref -> ticket being worked on
        self.hosts: dict[str, str] = {}                 # ref -> execution host ('mac', 'andijon', 'namangan')
        self.worker_info: dict[str, dict[str, str]] = {}  # ref -> {engine, model, model_label, account}
        self.stop_reasons: dict[str, str] = {}          # ref -> why its worker was stopped on purpose
        self.paused_refs: set[str] = set()              # refs paused from the app: off the queue, session kept (ticket fb299d1d)
        self.quiet_stops: set[str] = set()              # refs stopped by Jarvis's own tool while answering Sanjar: no separate [UPDATE]
        self.limit_stops: dict[str, tuple[float, str]] = {}  # ref -> (until, "pause"|"gemini"): stopped at Claude's 80% (b9f896e7)
        self.in_main: dict[str, str] = {}               # project -> ref of the worker in its main checkout
        self.finished: dict[str, float] = {}            # ticket ref -> when it finished (monotonic)
        self.message: Callable[[str], Awaitable] | None = None   # plain Telegram text to Sanjar
        self.last_sweep = 0.0
        self.held_logged = 0.0                          # last "held for RAM" log line (monotonic)
        self.last_start: dict[str, float] = {}          # project -> when its last worker started (fair turns)
        self.remote_parallel: dict[str, tuple[bool, str, float]] = {}   # project -> (git repo on its host?, why not, asked at)
        self.no_parallel: dict[str, str] = {}
        self.hold_logged: dict[tuple[str, str], float] = {}
        self.parallel_holds: dict[str, str] = {}        # ticket ref -> why it waits although the project is under its cap
        self.wait_reason = ""                           # why the next queued ticket isn't starting
        self.started: dict[str, float] = {}             # ref -> when its ticket started (epoch)
        self._adopted: set[str] = set()                 # refs whose live worker was adopted after a restart
        self._probed = -math.inf                        # last live usage reading asked for (monotonic)
        self._agy_probed = -math.inf                    # last early-reset Antigravity probe during Claude fallback
        self._gemini_checked = -math.inf                # last look for a free Gemini account at Claude's 80% (b9f896e7)
        self._projects_ver = projects_version()
        self._sync_task: asyncio.Task | None = None
        self._pay_task: asyncio.Task | None = None     # telling other nodes to drop workers (_pay_owed)
        self._paid_at = float("-inf")
        self._ended: dict[str, int] = {}               # ref -> pid of its ended worker, while the outcome is written
        self.retry_at: dict[str, float] = {}           # ref -> not started again before this (monotonic)
        self._last_track = 0.0
        self._last_orphan_check = time.monotonic()
        self._orphan_seen: dict[str, float] = {}

    async def run_forever(self, recover: bool = True):
        """recover: at Jarvis's start (workers of the old process are gone). False when the self-check
        restarts a dead runner task inside a running Jarvis: its workers may still be alive."""
        if recover:
            try:
                await self._recover()
            except Exception:                # a failed recovery used to kill the runner for good
                log.exception("recovering interrupted tickets failed")
        while True:
            try:
                await self._tick()
            except Exception:
                log.exception("runner tick failed")
            with contextlib.suppress(OSError):
                HEARTBEAT.touch()            # scripts/watchdog.sh restarts Jarvis if this goes stale
            now_mono = time.monotonic()
            if now_mono - self._last_orphan_check > ORPHAN_CHECK_EVERY:
                self._last_orphan_check = now_mono
                try:
                    await self._recover_orphans()
                except Exception:
                    log.exception("orphan-worker sweep failed")
            if now_mono - self.last_sweep > SWEEP_EVERY:
                self.last_sweep = now_mono
                try:
                    await self._close_stopped()
                    await self._retry_failed()
                    await self._sweep_stuck()
                    await close_chrome_of("mac", 30 * 60)      # pages the Mac worker opened for a step
                    await close_chrome_of("", 3 * 3600)        # and anything left over (ticket 3a61de45)
                    await asyncio.to_thread(workerscope.sweep, STATE)   # scopes of workers that are gone (ticket a959d976)
                except Exception:
                    log.exception("stuck-ticket sweep failed")
            await asyncio.sleep(POLL_SECONDS)

    async def _sweep_stuck(self):
        """Tickets sitting In Progress for STUCK_AFTER with no live worker (e.g. sub-agents that
        were killed): tell Sanjar once a day per ticket so nothing silently rots."""
        if not self.message:
            return
        told = _load_json(STUCK_TOLD)
        now = time.time()
        live = {t.ref for t in self.current.values()}
        stuck = []
        for project in board.boards():
            if project_stopped(project):
                continue                      # its tickets were closed; nothing there is waiting on him
            for t in await board.in_progress(project):
                if t.ref in live or t.jarvis in ("Queued", "Working"):
                    continue
                try:
                    edited = datetime.fromisoformat(t.edited.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    continue
                if now - edited < STUCK_AFTER or now - told.get(t.ref, 0) < 86400:
                    continue
                stuck.append((t, (now - edited) / 3600))
                told[t.ref] = now
        if stuck:
            STUCK_TOLD.write_text(json.dumps(told))
            await self.message(tgfmt.stuck([(t.ref, t.project, t.title, h, t.jarvis) for t, h in stuck[:15]]))

    async def _settle_restarts(self):
        """Tickets held as "Waiting" for their restart: Done once it happened, Failed if it never will
        (ticket 68ca829b: they were marked Done as soon as the restart was only queued)."""
        for ref in restartwait.refs(RESTART_TICKETS):
            st = restartwait.state(RESTART_TICKETS, ref)
            if st == "waiting" or ref in self.current:
                continue
            t = await board.find(ref)
            if t is not None and t.jarvis == "Waiting":
                if st == "done":
                    grants.revoke(ref)
                    why = restartwait.detail(RESTART_TICKETS, ref)
                    if why:
                        await self._write(t, jarvis="Done", note=f"the restart happened, but {why}", stage="done",
                                          log_lines=[f"Jarvis Done: the restart happened, but {why}"])
                        await self.notify(t, "done", f"The restart happened, but {why}.", [])
                    else:
                        await self._write(t, jarvis="Done", note="the restart happened", stage="done",
                                          log_lines=["Jarvis Done: the restart happened"])
                        await self.notify(t, "done", "The restart happened; Jarvis is running the new code.", [])
                else:
                    why = restartwait.detail(RESTART_TICKETS, ref) or "the restart did not happen"
                    await self._write(t, jarvis="Failed", note=f"the restart did not happen: {why}",
                                      log_lines=[f"Jarvis Failed: the restart did not happen ({why})"])
                    await self.notify(t, "failed", f"The restart did not happen: {why}", [])
                log.info("%s: restart %s", ref, st)
            if t is None or t.jarvis != "Working":
                restartwait.forget(RESTART_TICKETS, ref)

    async def _close_stopped(self):
        """A stopped project (projects.json "stopped") gets no workers, and its open tickets (Queued,
        Needs me, Failed) are taken off Jarvis's queue, so they don't sit there for days (ticket 01bca363)."""
        for project in board.boards():
            why = project_stopped(project)
            if not why:
                continue
            if self.targets(project):
                await self.stop_and_wait(project, f"the project is stopped ({why})")
            await close_project_tickets(project, why)

    async def _retry_failed(self):
        """Failed tickets on the board whose cause passes by itself (e.g. left from before this check, or
        failed on another node) go back in the queue too, within the same MAX_RETRIES."""
        for t in await board.with_jarvis("Failed"):
            cause = passing_cause(t.note)
            if cause and not project_stopped(t.project) and t.ref not in self.current:
                await self._retry(t, cause, t.note)

    async def _retry(self, card: Ticket, cause: str, result: str) -> bool:
        """Queue a ticket again whose failure passes by itself. False: it was retried enough already."""
        counts = _load_json(RETRIED)
        n = counts.get(card.ref, 0) + 1
        if n > MAX_RETRIES:
            return False
        counts[card.ref] = n
        RETRIED.write_text(json.dumps(counts))
        self.retry_at[card.ref] = time.monotonic() + RETRY_GAP
        self.finished[card.ref] = time.monotonic()
        await self._write(card, jarvis="Queued", note=f"queued again by itself ({n}/{MAX_RETRIES}): it failed because {cause}",
                          log_lines=[f"Failed because {cause}: {result.strip()[-600:]}",
                                     f"Queued again by itself ({n}/{MAX_RETRIES}); it starts in {RETRY_GAP // 60} min or later"])
        log.info("%s: failed because %s, queued again (%d/%d)", card.ref, cause, n, MAX_RETRIES)
        return True

    async def _recover_ticket(self, t: Ticket, pending: dict, counts: dict, alive: dict,
                              reason: str = "its worker stopped when Jarvis restarted") -> bool:
        """Adopt a live worker for `t`, or re-queue/fail it if the worker is gone. Returns True if adopted."""
        if t.ref in pending:
            return False                  # its result is saved; _flush_pending writes it
        w = alive.get(t.ref)
        w_host = (w.get("host") or NODE_NAME) if w else NODE_NAME
        adopted = False
        if w and w_host == NODE_NAME:
            if (_pid_alive(int(w.get("pid", 0))) and not procid.reused(w)) or _has_result(Path(w.get("log", ""))):
                adopted = True
        elif w and w_host in (*_remote_hosts(), "mac"):   # any primary follows its workers on the other nodes
            try:
                st = await _poll_for_recover(w_host, t.ref)
            except Exception as e:
                # Unreachable is not gone (ticket b3cb4d6b): its worker probably still runs, so follow it.
                # _follow_remote keeps retrying and its stall rule re-queues the ticket if the node never returns.
                log.warning("%s: node %s did not answer at recovery (%s); adopting its worker anyway", t.ref, w_host, e)
                adopted = True
            else:
                has_remote_tail = int(st.get("file_size") or 0) > int(w.get("remote_offset") or 0)
                if st.get("known") and (st.get("alive") or has_remote_tail or _has_result(Path(w.get("log", "")))):
                    w = {**w, "remote_mtime": float(st.get("log_mtime") or 0.0)}
                    adopted = True
            if not adopted and _has_result(Path(w.get("log", ""))):
                adopted = True            # it had finished and its node was already told to forget it: write its result
        if adopted:
            self._adopt(t, w)             # still running (or finished meanwhile): carry on with it
            return True
        if w is not None:
            _forget_worker(t.ref, w)
        n = counts.get(t.ref, 0) + 1
        if n <= MAX_REQUEUES:
            counts[t.ref] = n
            await self._write(t, jarvis="Queued", note=f"queued again: {reason}",
                              log_lines=[f"Queued again: {reason} ({n}/{MAX_REQUEUES})"])
            log.info("%s: re-queued (%s; %d/%d)", t.ref, reason, n, MAX_REQUEUES)
        else:
            await self._write(t, jarvis="Failed", note="worker stopped unexpectedly too often; queue it again to retry")
            await self.notify(t, "failed", f"Its worker stopped unexpectedly several times ({reason}).", [])
        return False

    async def _recover(self):
        """Tickets left Working when Jarvis starts: their worker is gone. A result that couldn't be
        written is applied from PENDING; otherwise the ticket goes back in the queue (it starts over),
        up to MAX_REQUEUES times, then Failed."""
        pending, counts, alive = _load_json(PENDING), _load_json(REQUEUED), _workers()
        for t in await board.with_jarvis("Working"):
            await self._recover_ticket(t, pending, counts, alive)
        REQUEUED.write_text(json.dumps(counts))
        for ref in set(alive) - {p_ref for p_ref in self._adopted}:
            _forget_worker(ref, alive[ref])      # its ticket isn't Working any more

    async def _recover_orphans(self):
        """Periodically recover Working tickets across all projects whose worker vanished mid-run."""
        pending, counts, alive = _load_json(PENDING), _load_json(REQUEUED), _workers()
        now_mono, now_epoch = time.monotonic(), time.time()
        working = await board.with_jarvis("Working")
        seen_now = set()
        changed = False
        for t in working:
            if (t.ref in self.running or t.ref in self.current or t.ref in pending
                    or project_stopped(t.project)):
                self._orphan_seen.pop(t.ref, None)
                continue
            seen_now.add(t.ref)
            first_seen = self._orphan_seen.setdefault(t.ref, now_mono)
            edited_age = 0.0
            if getattr(t, "edited", ""):
                with contextlib.suppress(ValueError):
                    edited_age = now_epoch - datetime.fromisoformat(t.edited.replace("Z", "+00:00")).timestamp()
            if (now_mono - first_seen) < ORPHAN_WORKING_AFTER and edited_age < ORPHAN_WORKING_AFTER:
                continue
            self._orphan_seen.pop(t.ref, None)
            before = counts.get(t.ref, 0)
            await self._recover_ticket(t, pending, counts, alive,
                                       reason="its worker disappeared while Working")
            if counts.get(t.ref, 0) != before:
                changed = True
        for ref in list(self._orphan_seen):
            if ref not in seen_now:
                self._orphan_seen.pop(ref, None)
        if changed:
            REQUEUED.write_text(json.dumps(counts))

    async def _recover_stalled(self, card: Ticket, handle: WorkerProc) -> None:
        """Re-queue (up to MAX_STALL_RECOVERIES) or fail a worker that stalled with zero output."""
        counts = _load_json(STALL_RECOVERIES)
        prev = counts.get(card.ref)
        n = (int(prev.get("count", 0)) if isinstance(prev, dict) else int(prev or 0)) + 1
        mins = max(1, int(round(handle.stall_idle_s / 60)))
        step = handle.current_step or "unknown step"
        counts[card.ref] = {"count": n, "step": step, "at": time.time(), "idle_s": round(handle.stall_idle_s, 1)}
        with contextlib.suppress(OSError):
            STALL_RECOVERIES.write_text(json.dumps(counts))
        if n <= MAX_STALL_RECOVERIES:
            self.retry_at[card.ref] = time.monotonic() + STALL_RETRY_GAP
            await self._write(
                card,
                jarvis="Queued",
                note=f"worker stalled ({mins} min on {step}); queued again to recover ({n}/{MAX_STALL_RECOVERIES})",
                log_lines=[
                    f"Stalled: no worker activity for {mins} min (step: {step}); Jarvis stopped the worker to recover.",
                    f"Queued again automatically ({n}/{MAX_STALL_RECOVERIES}) — next run checks existing work and wraps hanging steps with a timeout.",
                ],
            )
            log.warning("%s [%s]: stalled for %d min on %r; auto-requeued (%d/%d)",
                        card.ref, card.project, mins, step, n, MAX_STALL_RECOVERIES)
            return
        msg = (f"Worker stalled {n} times (latest: {mins} min on {step}) and could not recover automatically. "
               "Check the worker log and queue it again once the hanging step is fixed.")
        await self._write(card, jarvis="Failed", note=msg[:1900], log_lines=[f"Jarvis Failed: {msg}"])
        self.finished[card.ref] = time.monotonic()
        log.warning("%s [%s]: stalled %d times (latest %d min on %r); marked Failed",
                    card.ref, card.project, n, mins, step)
        await self.notify(card, "failed", msg, [])

    def _adopt(self, t: Ticket, w: dict) -> None:
        """A worker that outlived the old Jarvis: follow its log to the end like any other (ticket 2475b845)."""
        log.info("%s: adopted its running worker (pid %s) after the restart", t.ref, w.get("pid"))
        self._adopted.add(t.ref)
        self._launch(t, adopt=w)

    def _launch(self, t: Ticket, adopt: dict | None = None) -> None:
        task = asyncio.create_task(self._work(t, adopt=adopt), name=f"worker:{t.project}:{t.ref}")
        self.last_start[t.project] = time.monotonic()
        self.running[t.ref] = task
        self.project_of[t.ref] = t.project

        def done(_t, ref=t.ref):
            self.running.pop(ref, None)
            self.project_of.pop(ref, None)
        task.add_done_callback(done)

    def count(self, project: str) -> int:
        """Workers running (or starting) on this project."""
        return sum(1 for p in self.project_of.values() if p == project)

    async def _write(self, card: Ticket, *, jarvis: str | None = None, note: str | None = None,
                     stage: str | None = None, log_lines: list[str] | None = None, keep: bool = True) -> bool:
        """Write a ticket's state and log to its board, retrying; if the board stays unreachable (GitHub
        rate limit...), keep it in PENDING to write later, also across restarts, so a finished
        worker's result is never lost (aet-11, 2026-11-04). False = not written yet."""
        for wait in WRITE_TRIES:
            await asyncio.sleep(wait)
            try:
                await board.update(card, jarvis=jarvis, note=note, stage=stage)
                if log_lines:
                    await board.append_log(card.page_id, log_lines)
                return True
            except Exception as e:
                err = e
        log.warning("%s: board write failed (%s), %s", card.ref, str(err)[:150], "kept for later" if keep else "dropped")
        if keep:
            pending = _load_json(PENDING)
            old = pending.get(card.ref, {})
            pending[card.ref] = {"project": card.project, "page_id": card.page_id, "ref": card.ref,
                                 "title": card.title, "url": card.url,
                                 "jarvis": jarvis or old.get("jarvis"), "note": note if note is not None else old.get("note"),
                                 "stage": stage or old.get("stage"), "log": old.get("log", []) + (log_lines or [])}
            PENDING.write_text(json.dumps(pending, ensure_ascii=False))
        return False

    async def _flush_pending(self):
        """Write saved results whose board write failed before."""
        if not PENDING.exists() or time.monotonic() - getattr(self, "_flushed", 0) < 60:
            return
        self._flushed = time.monotonic()
        pending = _load_json(PENDING)
        for ref, p in list(pending.items()):
            card = Ticket(page_id=p["page_id"], ref=ref, project=p["project"], title=p.get("title", ""),
                          status="", jarvis="", note="", sprint="", url=p.get("url", ""))
            try:
                await board.update(card, jarvis=p.get("jarvis"), note=p.get("note"), stage=p.get("stage"))
                if p.get("log"):
                    await board.append_log(card.page_id, p["log"])
            except Exception:
                continue
            latest = _load_json(PENDING)     # re-read: a worker may have saved a result while we were writing
            if latest.get(ref) == p:
                latest.pop(ref)
                PENDING.write_text(json.dumps(latest, ensure_ascii=False))
            log.info("%s: saved result written to the board", ref)

    def _write_runner_status(self, now_mono: float | None = None) -> None:
        now_mono = time.monotonic() if now_mono is None else now_mono
        workers = []
        for ref, c in sorted(self.current.items()):
            proc = self.procs.get(ref)
            workers.append({
                "ref": ref,
                "project": c.project,
                "host": self.hosts.get(ref, NODE_NAME),
                "step": proc.current_step if proc else "starting",
                "idle_s": round(max(0.0, now_mono - proc.last_activity), 1) if proc else 0.0,
                "stalled": bool(proc and proc.stalled),
            })
        with contextlib.suppress(OSError):
            RUNNER_STATUS.write_text(json.dumps({
                "at": time.time(),
                "running": sorted(self.running),
                "waiting": self.wait_reason,
                "held_parallel": dict(self.parallel_holds),
                "workers": workers,
            }))

    def _track_workers(self) -> None:
        """Actively check running workers for stalls and keep runner_status.json fresh."""
        now_mono = time.monotonic()
        for ref, proc in list(self.procs.items()):
            action = proc.check_watchdog(now_mono)
            if action == "stalled":
                log.warning("%s [%s]: worker stalled for %.0fs (%s); terminating to recover",
                            ref, self.project_of.get(ref, "?"), proc.stall_idle_s, proc.current_step)
        if now_mono - self._last_track >= TRACK_EVERY:
            self._last_track = now_mono
            self._write_runner_status(now_mono)

    async def _tick(self):
        cutoff = time.monotonic() - 120
        self.finished = {ref: ts for ref, ts in self.finished.items() if ts > cutoff}
        self._track_workers()
        await self._requeue_after()
        await self._settle_holds()
        await self._flush_pending()
        await self._settle_restarts()
        if (time.monotonic() - self._paid_at > FORGET_EVERY and (self._pay_task is None or self._pay_task.done())
                and _load_json(FORGET)):
            self._paid_at = time.monotonic()
            self._pay_task = asyncio.create_task(_pay_owed(lambda host, ref: self.hosts.get(ref) == host),
                                                 name="owed-worker-cleanups")
        cur_ver = projects_version()
        if cur_ver != self._projects_ver:
            self._projects_ver = cur_ver
            if gitsync.auto_enabled() and (self._sync_task is None or self._sync_task.done()):
                self._sync_task = asyncio.create_task(gitsync.sync_all_local_async(), name="gitsync-projects-reload")
        # A waiting restart no longer holds the queue (ticket 7b8178cf): workers run in their own systemd scope and
        # survive it, so there is nothing to drain. The restart script only waits for calls, chat answers and old
        # workers still inside the unit's cgroup; get_status shows what it waits for (restart_note).
        until = limited_until()
        state = limit_state()
        eff_engine = accounts.active_engine(JARVIS_ENGINE)
        engine_name = state.get("engine") or ("Gemini" if eff_engine == "antigravity" else "Claude")
        if accounts.configured_engine(JARVIS_ENGINE) == "antigravity" and (until > time.time() or accounts.is_claude_fallback(JARVIS_ENGINE)):
            probe_early = False
            if accounts.is_claude_fallback(JARVIS_ENGINE) and time.monotonic() - self._agy_probed > PROBE_EVERY:
                self._agy_probed = time.monotonic()
                probe_early = True
            sw = await accounts.check_available_after_limit(probe_early=probe_early)
            if sw and sw.switched:
                log.info("account %s is available; ending %s", sw.new_email, "Claude fallback" if sw.returned_from_fallback else "usage-limit hold")
                if sw.newly_switched and usagewatch.sender:
                    peers_note = f" (synced to {', '.join(sw.synced_nodes)})" if sw.synced_nodes else ""
                    if sw.returned_from_fallback:
                        await usagewatch.sender(f"🔄 Antigravity account {sw.new_email} reset{peers_note}; switching back from Claude to Antigravity.")
                    else:
                        await usagewatch.sender(f"🔄 Switched Antigravity account to {sw.new_email}{peers_note}; resuming workers.")
                self._clear_limit_hold()
                until = 0.0
        if until > time.time() and usagewatch.allowed_since(self._hold_since()):
            log.info("%s usage was reset early: ending the hold now", engine_name)
            until = 1.0                      # the "it has reset" branch below clears it
        if until > time.time():              # the usage limit: every worker would stop at once
            if time.monotonic() - self._probed > PROBE_EVERY:
                self._probed = time.monotonic()
                asyncio.create_task(usagewatch.probe())     # its reading may end the hold on a later tick
            nxt = self.pick(await board.queued())
            if nxt:
                self._waiting(nxt[0], f"the {engine_name} usage limit; it resets at "
                              + time.strftime("%H:%M", time.localtime(until - LIMIT_MARGIN)))
            return
        await usagewatch.report_reset()      # "the 5-hour limit has reset", once after a hit
        if until:                            # it has reset: paused tickets are Queued and start now
            state = limit_state()
            state.pop("until", None)
            USAGE_LIMIT.write_text(json.dumps(state))
            log.info("usage limit reset: resuming %s", ", ".join(state.get("refs", [])) or "the queue")
        if await self._claude_pause_hold():
            return
        queued = await board.queued()
        await self.refresh_parallel(queued)
        for t in self.pick(queued):
            if self.running and time.monotonic() - max(self.last_start.values(), default=0) < START_GAP:
                return                       # one start at a time; the next check measures it first
            if not await asyncio.to_thread(online):
                self._waiting(t, "no internet (workers would fail at once); it starts when it's back")
                return
            t_host = await self._resolve_host(t)
            if t_host is None:
                pinned = board.pinned_to(t) or board.ticket_host(t)
                label = board.host_label(pinned)
                self._waiting(t, f"{label} (this ticket can only run there); it starts when {label} is back")
                continue                     # only this ticket waits; the others can start
            if t_host == NODE_NAME:
                local_count = sum(1 for r in self.running
                                  if self.hosts.get(r, project_host(self.project_of.get(r, ""))) == NODE_NAME)
                pids = [p.pid for p in self.procs.values()
                        if getattr(p, "host", NODE_NAME) == NODE_NAME and p.returncode is None]
                ok, why = ramguard.can_start(local_count, worker_pids=pids)
                if not ok:                       # 8 GB Mac: local tickets wait until RAM frees up; remote builds keep running
                    self._waiting(t, why)
                    return
            self._waiting(None, "")
            self._launch(t)

    async def _claude_pause_hold(self) -> bool:
        """Sanjar (ticket b9f896e7): "stop the workers if the limit is 80% for the claude accounts", then "do not
        stop them completely: it should switch to gemini if freed usage". When a Claude window is at
        usagewatch.PAUSE_AT or more:
        - if an Antigravity account has both its 5-hour and weekly usage free, Jarvis goes back to Gemini and
          the workers still on Claude are moved there (stopped, back to Queued, they start again on Gemini);
        - else the Claude workers are stopped (back to Queued, they continue later) and none start, until
          Claude's window resets or a Gemini account frees up (checked every GEMINI_CHECK_EVERY).
        True = hold new starts."""
        engine = accounts.active_engine(JARVIS_ENGINE)
        on_claude = [ref for ref, proc in self.procs.items()
                     if (self.worker_info.get(ref) or {}).get("engine") == "claude" and proc.returncode is None
                     and ref not in self.limit_stops and ref not in self.stop_reasons]
        over = usagewatch.claude_over() if engine == "claude" or on_claude else {}
        switch_note = ""
        if over and engine == "claude" and accounts.configured_engine(JARVIS_ENGINE) == "antigravity" \
                and time.monotonic() - self._gemini_checked > GEMINI_CHECK_EVERY:
            self._gemini_checked = time.monotonic()
            sw = await accounts.check_available_after_limit(probe_all=True)
            if sw and sw.switched:
                self._clear_limit_hold()
                engine = accounts.active_engine(JARVIS_ENGINE)
                if sw.newly_switched:
                    peers = f" (synced to {', '.join(sw.synced_nodes)})" if sw.synced_nodes else ""
                    switch_note = (f"🔄 Claude's {over['kind']} usage is at {over['util']:.0%}, and Antigravity account "
                                   f"{sw.new_email} has free usage{peers}: switched to Gemini, workers keep going.")
                log.info("claude at %.0f%%: back to Antigravity account %s", over["util"] * 100, sw.new_email)
        if not over:
            if note := usagewatch.end_claude_pause(engine):
                log.info("claude usage pause over: the queue goes on")
                await self._usage_note(note)
            return False
        if engine != "claude":               # Gemini has room: Claude workers move over, the queue goes on
            for ref in on_claude:
                self.limit_stops[ref] = (0.0, "gemini")
                self.procs[ref].terminate()
            if on_claude:
                log.info("claude at %.0f%%: moving %s to Gemini", over["util"] * 100, ", ".join(on_claude))
                switch_note += (" " if switch_note else "") + f"Moving {', '.join(on_claude)} from Claude to Gemini."
            ended = usagewatch.end_claude_pause(engine)
            if switch_note or ended:
                await self._usage_note(switch_note or ended)
            return False
        for ref in on_claude:
            self.limit_stops[ref] = (over["until"], "pause")
            self.procs[ref].terminate()
        if on_claude:
            log.info("claude %s usage at %.0f%%: stopping %s until %s", over["kind"], over["util"] * 100,
                     ", ".join(on_claude), time.strftime("%a %H:%M", time.localtime(over["until"])))
        gemini = accounts.configured_engine(JARVIS_ENGINE) == "antigravity"
        if note := usagewatch.start_claude_pause(over, on_claude, gemini_checked=gemini):
            await self._usage_note(note)
        nxt = self.pick(await board.queued())
        if nxt:
            self._waiting(nxt[0], f"Claude's {over['kind']} usage is at {over['util']:.0%} (workers pause at "
                          f"{usagewatch.PAUSE_AT:.0%}){' and no Gemini account is free' if gemini else ''}; "
                          f"it resets at {usagewatch._day(over['until'])}")
        return True

    @staticmethod
    async def _usage_note(note: str) -> None:
        if usagewatch.sender:
            try:
                await usagewatch.sender(note)
            except Exception:
                log.exception("couldn't send a usage note")

    @staticmethod
    def restart_note() -> str:
        """get_status line while a safe restart waits (its script writes what it waits for into the flag file)."""
        if not RESTART_PENDING.exists():
            return ""
        try:
            why = RESTART_PENDING.read_text().strip()
        except OSError:
            why = ""
        return "Restart pending" + (f", waiting for: {why}" if why else "") + ". The queue is NOT held: new workers keep starting."

    def _parallel_ok(self, project: str) -> bool:
        """Can a second worker run on `project`? For a project hosted on another node the answer comes from that node's
        repo (see refresh_parallel), not from this node's disk, where the code isn't (ticket c0521e21)."""
        if project in self.remote_parallel:
            return self.remote_parallel[project][0]
        return can_parallel(project)

    def _hold_note(self, t: Ticket, why: str) -> None:
        """Say once in a while why a ticket isn't started although the project is below its cap."""
        key = (t.ref, why)
        if time.monotonic() - self.hold_logged.get(key, -1e9) > 300:
            self.hold_logged[key] = time.monotonic()
            log.info("holding %s [%s]: %s", t.ref, t.project, why)
        self.parallel_holds[t.ref] = why

    async def refresh_parallel(self, queued: list[Ticket]) -> None:
        """Ask the node that hosts a busy project whether its code is a git repo (answers kept 60 s)."""
        self.parallel_holds = {}
        rhosts = _remote_hosts()
        for project in {t.project for t in queued if self.count(t.project)}:
            host = project_host(project)
            if host == NODE_NAME or host not in rhosts:
                self.remote_parallel.pop(project, None)
                continue
            have = self.remote_parallel.get(project)
            if have and time.monotonic() - have[2] < 60:
                continue
            folders = list(PROJECTS.get(project, {}).get("folders", []))
            try:
                ok, why = await remote.can_parallel(host, folders)
            except Exception as e:
                ok, why = False, f"couldn't ask {host}: {str(e)[:80]}"
            self.remote_parallel[project] = (ok, why, time.monotonic())
            self.no_parallel[project] = "" if ok else (why or f"its folder is not a git repo on {host}")

    def _waiting(self, t: Ticket | None, why: str):
        """Remember (and log, at most every 5 min) why the next ticket waits; Jarvis shows it in get_status."""
        reason = f"{t.ref} [{t.project}] waits: {why} ({len(self.running)} running)" if t else ""
        if reason and (reason != self.wait_reason or time.monotonic() - self.held_logged > 300):
            log.info("holding %s", reason)
            self.held_logged = time.monotonic()
        if reason != self.wait_reason:
            self.wait_reason = reason
            self._write_runner_status()
        else:
            self.wait_reason = reason

    async def _settle_holds(self):
        """A show-first hold ends when its ticket is Done on his word, dropped, deleted or taken off the queue (ticket
        b3e5a60b). Parked tickets of a ticket that was finished are queued by showfirst; those of one that was dropped,
        deleted or taken off stay UNQUEUED and the lead hears about them, because nothing starts without his reply."""
        if not showfirst.held_refs():
            return
        try:
            events = await showfirst.settle()
        except Exception:
            log.exception("settling show-first holds failed")
            return
        for ev in events:
            log.info("show-first hold of %s ended (%s): %s", ev["held"], ev["how"], ev["parked"])
            if ev["how"] != "dropped":
                continue
            try:
                card = await board.find_any(ev["parked"][0])
                if not card:
                    continue
                refs = ", ".join(ev["parked"])
                await self.notify(card, "held", (
                    f"Sanjar asked to see ticket {ev['held']}'s result first, but that ticket was dropped, deleted or taken "
                    f"off the queue, so the hold ended. These {ev['project']} tickets were waiting for his reply and are "
                    f"filed but NOT queued: {refs}. Decide: queue_ticket each one he wants, or leave them."), [])
            except Exception:
                log.exception("telling the lead about the ended hold of %s failed", ev["held"])

    async def _requeue_after(self):
        """Tickets set aside so an urgent one could go first go back in the queue once it has started."""
        if not REQUEUE_AFTER.exists() or time.monotonic() - getattr(self, "_requeue_checked", 0) < 60:
            return
        self._requeue_checked = time.monotonic()
        wait = _load_json(REQUEUE_AFTER)
        for first, later in list(wait.items()):
            t = await board.find_any(first)
            if t and t.jarvis == "Queued":
                continue                      # not started yet
            for ref in later:
                lt = await board.find_any(ref)
                if lt and not lt.jarvis:
                    await board.update(lt, jarvis="Queued", note=f"queued again: {first} has started")
                    log.info("re-queued %s now that %s started", ref, first)
            wait.pop(first)
        REQUEUE_AFTER.write_text(json.dumps(wait))

    def pick(self, queued: list[Ticket]) -> list[Ticket]:
        """Which queued tickets to start, best first (Sanjar, 2026-11-04: no project starves the rest):
        one per project per check (its own order, or its earliest deadline; a project may run up to
        project_cap() workers at once, the extra ones in git worktrees), tickets with a "Due" date first
        (soonest first), then the project whose last worker started longest ago, so a project with
        a long queue can't keep the slots from the others."""
        heads: dict[str, tuple[int, Ticket]] = {}
        for i, t in enumerate(queued):
            if t.ref in self.running:          # its worker is starting; a slow board still says Queued
                continue
            n = self.count(t.project)
            if n and n >= project_cap(t.project):
                continue
            if n and not self._parallel_ok(t.project):
                self._hold_note(t, f"{n} already running and {self.no_parallel.get(t.project) or 'it has no git repo to give a second worker its own worktree'}")
                continue
            if not board.startable(t):               # a follow-up waiting for its time or for another ticket
                continue
            if project_stopped(t.project):           # _close_stopped takes it off the queue
                continue
            if self.retry_at.get(t.ref, 0) > time.monotonic():   # queued again after a passing failure: not yet
                continue
            if t.ref in self.finished:
                # just finished (the board may still read as Queued for a moment); don't re-run it
                log.info("skipping %s: finished %.0fs ago", t.ref, time.monotonic() - self.finished[t.ref])
                continue
            have = heads.get(t.project)
            if have is None or (t.due and (not have[1].due or t.due < have[1].due)):
                heads[t.project] = (i, t)
        order = sorted(heads.values(), key=lambda it: (not it[1].due, it[1].due or "",
                                                       self.last_start.get(it[1].project, 0.0), it[0]))
        return [t for _, t in order]

    def _record_worker_info(self, ref: str, engine: str, agy_email: str = "") -> None:
        model = AGY_WORKER_MODEL if engine == "antigravity" else BRAIN_MODEL
        acct = agy_email if engine == "antigravity" else accounts.claude_account_info().get("email", "")
        self.worker_info[ref] = {
            "engine": engine,
            "model": model,
            "model_label": format_model_name(model),
            "account": acct,
        }

    def snapshot(self) -> dict:
        """For the phone app (ticket 0815c76f): how many workers run and what each is doing right now."""
        workers = []
        now_mono = time.monotonic()
        for ref, card in sorted(self.current.items(), key=lambda it: self.started.get(it[0], 0)):
            path = worker_log(card.project, ref)
            step, active = last_step(path) if path else ("starting", 0.0)
            proc = self.procs.get(ref)
            info = self.worker_info.get(ref) or {}
            idle_s = (max(0.0, now_mono - proc.last_activity) if proc
                      else max(0.0, time.time() - active) if active
                      else max(0.0, time.time() - self.started.get(ref, time.time())))
            workers.append({"project": card.project, "ref": ref, "title": card.title, "url": card.url,
                            "plain_title": workerview.plain_title(card.title, card.project),
                            "stage": workerview.loop_stage(card.title),
                            "employee": card.employee,
                            "plain_step": workerview.plain_step(step),
                            "host": self.hosts.get(ref, NODE_NAME),
                            "engine": info.get("engine", ""),
                            "model": info.get("model", ""),
                            "model_label": info.get("model_label", ""),
                            "account": info.get("account", ""),
                            "started": self.started.get(ref, 0.0), "step": step, "active": active,
                            "idle_seconds": round(idle_s, 1),
                            "stalled": bool(proc and proc.stalled)})
        limits = usagewatch.current_status()
        eff = limits.get("engine") or accounts.active_engine(JARVIS_ENGINE)
        models = usagewatch.engine_models(eff)
        active_model = limits.get("active_model") or models["brain_model"]
        active_model_label = limits.get("active_model_label") or models["brain_model_label"]
        agy_acct = limits.get("antigravity_account") or accounts.active_email()
        claude_acct = limits.get("claude_account") or accounts.claude_account_info().get("email", "")
        active_acct = limits.get("active_account") or (claude_acct if eff == "claude" else agy_acct)
        return {"count": len(workers), "workers": workers, "waiting": self.wait_reason, "at": time.time(),
                "limits": limits, "limit_status": usagewatch.limit_summary(),
                "active_account": active_acct,
                "antigravity_account": agy_acct,
                "claude_account": claude_acct,
                "claude_available": accounts.claude_token_saved() or bool(claude_acct),
                "accounts": accounts.status_summary(),
                "active_engine": eff,
                "active_model": active_model,
                "active_model_label": active_model_label,
                "fallback": accounts.fallback_info()}

    def progress(self, project: str, ticket: str = "") -> str:
        """For the worker_progress tool: the live log of a project's worker (or a past ticket's)."""
        live = {t.project for t in self.current.values()}
        name = next((p for p in {*live, *board.boards(), *(l.stem.rsplit("-", 1)[0] for l in LOGS.glob("*-*.jsonl"))}
                     if p.lower() == project.strip().lower()), project)
        current = next((t for t in self.current.values() if t.project == name and (not ticket or t.ref == ticket)), None)
        path = worker_log(name, ticket or (current.ref if current else ""))
        if not path:
            return f"No worker log for {project!r}" + (f" ticket {ticket}" if ticket else "") + "."
        return progress_text(path, running=current is not None and path.stem.endswith(current.ref))

    def targets(self, target: str) -> list[str]:
        """Refs of the running workers a name means: a ticket ref, or a project (all its workers)."""
        t = target.strip().lower()
        return [ref for ref, c in self.current.items() if ref.lower() == t or c.project.lower() == t]

    def stop_project(self, target: str, reason: str = "Sanjar used /stop", quiet: bool = False) -> bool:
        """Stop workers on purpose (a project: all of its workers; a ticket ref: that one). Their tickets go off
        the queue (not "Failed")."""
        hit = False
        for ref in self.targets(target):
            proc = self.procs.get(ref)
            if proc and proc.returncode is None:
                self.stop_reasons[ref] = reason
                if quiet:
                    self.quiet_stops.add(ref)
                proc.terminate()
                hit = True
        return hit

    def pause_ticket(self, ref: str, reason: str = "paused in the app") -> bool:
        """Pause one running ticket (ticket fb299d1d): its worker is stopped and the ticket goes off the queue like a
        stop, but its session is kept, so queueing it again continues the same conversation instead of starting over.
        False if no worker is running for it."""
        ref = ref.strip().lower()
        if ref not in self.current:
            return False
        self.paused_refs.add(ref)
        if not self.stop_project(ref, reason, quiet=False):
            self.paused_refs.discard(ref)
            return False
        return True

    async def stop_and_wait(self, target: str, reason: str, timeout: float = 30, quiet: bool = False) -> list[Ticket]:
        """stop_project, then wait until those workers have wrapped up; returns the tickets they were on."""
        refs = self.targets(target)
        cards = [self.current[r] for r in refs if r in self.current]
        if not self.stop_project(target, reason, quiet):
            return []
        end = time.monotonic() + timeout
        escalate_at = time.monotonic() + STALL_KILL_GRACE
        escalated = False
        while any(r in self.current for r in refs) and time.monotonic() < end:
            if not escalated and time.monotonic() >= escalate_at:
                escalated = True
                for r in refs:
                    proc = self.procs.get(r)
                    if proc and proc.returncode is None:
                        proc.force_kill()
            await asyncio.sleep(0.5)
        return cards

    async def _host_online(self, host: str, fresh: bool = False) -> bool:
        if host == NODE_NAME:
            return True
        if host == "mac":
            return IS_MAC or await maclink.available(fresh=fresh)
        if host in _remote_hosts():
            return await remote.node_available(host, fresh=fresh)
        return False

    async def _resolve_host(self, card: Ticket, fresh: bool = False, exclude: set[str] | None = None) -> str | None:
        """Pick the online execution host for `card`, or None if pinned to an offline host.

        Unpinned tickets fall back when their project's host is offline (e.g. Namangan -> Satira/Madaniyat,
        or Mac -> current node); pinned tickets wait for their own machine.
        """
        excluded = set(exclude or ())
        pinned = board.pinned_to(card)
        if pinned:
            if pinned in excluded:
                return None
            return pinned if await self._host_online(pinned, fresh=fresh) else None
        want = board.ticket_host(card)
        rhosts = _remote_hosts()
        if want == "mac":
            candidates = ["mac", NODE_NAME, *(r for r in rhosts if r != NODE_NAME)]
        elif want in rhosts:
            candidates = [want, *(r for r in rhosts if r != want), NODE_NAME, "mac"]
        else:
            return None if want in excluded else want
        seen: list[str] = []
        for h in candidates:
            if h and h not in excluded and h not in seen:
                seen.append(h)
        for cand in seen:
            if await self._host_online(cand, fresh=fresh):
                return cand
        return None

    async def _ensure_local_repos(self, card: Ticket, need_parallel: bool) -> list[Path]:
        """Bring local project repos up to origin/dev (and clone missing ones from Mac on failover)."""
        if not gitsync.auto_enabled():
            return project_dirs(card.project)
        proj_folders = list(PROJECTS.get(card.project, {}).get("folders", []))
        await asyncio.to_thread(folderlinks.ensure)   # folders kept outside ~/dev on this node (ticket cefc5569)
        if not IS_MAC and proj_folders:
            missing = [rel for rel in proj_folders if not (DEV / rel).exists()]
            if missing and await maclink.available():
                res = await maclink.call("discover_repos", timeout=30, folders=missing)
                if res.get("ok"):
                    dev_root = DEV.resolve()
                    for rel, url in (res.get("origins") or {}).items():
                        dst = (DEV / rel).resolve()
                        if dev_root not in dst.parents or (dst / ".git").exists() or not url:
                            continue
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        with contextlib.suppress(Exception):
                            await asyncio.to_thread(
                                subprocess.run,
                                ["git", "clone", url, str(dst)],
                                env={**os.environ, **GIT_ENV},
                                capture_output=True, text=True, timeout=180,
                            )
        if proj_folders:
            if not need_parallel:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(gitsync.follow_dev_folders, proj_folders)
            else:
                seen_repos: set[Path] = set()
                for d in project_dirs(card.project):
                    repo = await asyncio.to_thread(git_root, d)
                    if repo and repo not in seen_repos:
                        seen_repos.add(repo)
                        with contextlib.suppress(Exception):
                            await asyncio.to_thread(
                                subprocess.run,
                                ["git", "-C", str(repo), "fetch", "origin", "--prune"],
                                env={**os.environ, **GIT_ENV},
                                capture_output=True, text=True, timeout=60,
                            )
        return project_dirs(card.project)

    async def _work(self, card: Ticket, adopt: dict | None = None):
        """adopt: a worker still running from before a Jarvis restart (WORKERS entry): follow it, don't start one.

        The worker's entry goes only once its outcome is on the board (or in PENDING). It used to go as soon as the
        worker ended, before the cleanup, the syncs and the board write: a Jarvis restart in those seconds found a
        Working ticket without a worker and ran the finished work all over again (f3ec4d17, ticket ce881bd7)."""
        try:
            await self._run_ticket(card, adopt)
        except asyncio.CancelledError:
            self._ended.pop(card.ref, None)        # Jarvis is stopping: the next one adopts it and finishes this
            raise
        finally:
            pid = self._ended.pop(card.ref, None)
            if pid is not None and (_workers().get(card.ref) or {}).get("pid") == pid:
                _set_worker(card.ref, None)

    async def _run_ticket(self, card: Ticket, adopt: dict | None = None):
        _mark_from_sanjar(card)
        await self._mark_show_first(card)
        if not adopt and not card.employee and localboard.is_local(card.project):
            # a ticket that reached the runner with nobody on it (filed before this rule) gets one now (ticket abd14ccc)
            card.employee = employees.pick(card.title, localboard.details(card.ref)["text"])
            if card.employee:
                localboard.set_fields(card.ref, employee=card.employee)
        intended_host = (adopt or {}).get("host") or board.ticket_host(card)
        if adopt:
            host = intended_host
        else:
            host = await self._resolve_host(card, fresh=True)
            if host is None:
                pinned = board.pinned_to(card) or intended_host
                log.info("%s: %s went away just before it started, back to the queue",
                         card.ref, board.host_label(pinned))
                self.finished[card.ref] = time.monotonic()
                return
            if host != intended_host:
                log.info("%s: %s is offline, falling back to %s", card.ref, intended_host, host)
        rhosts = _remote_hosts()
        # a Mac project's ticket while a server runs Jarvis goes to the Mac through the Mac link (ticket 757ea014)
        is_remote = host != NODE_NAME and host in (*rhosts, "mac")
        proj_folders = list(PROJECTS.get(card.project, {}).get("folders", []))
        rel_folders = proj_folders if is_remote else []
        dirs = project_dirs(card.project)
        shots = SHOTS / card.ref
        shots.mkdir(exist_ok=True)
        self.hosts[card.ref] = host
        if adopt:
            log.info("following %s's worker again on %s (pid %s)", card.ref, host, adopt.get("pid"))
            if not adopt.get("worktrees"):
                self.in_main[card.project] = card.ref
        else:
            start_note = (f"starting on {host} ({intended_host} offline)"
                          if host != intended_host else f"starting on {host}")
            log.info("start %s on %s (%s)", card.line(), host, rel_folders[0] if rel_folders else dirs[0])
            if not await self._write(card, jarvis="Working", note=start_note, stage="doing", keep=False):
                self.finished[card.ref] = time.monotonic()   # board unreachable: leave it Queued, retry later
                self.hosts.pop(card.ref, None)
                return
        if not adopt:
            await gitsync.auto_ensure_project(card.project)

        worktrees: list[tuple[Path, Path]] = [(Path(a), Path(b)) for a, b in (adopt or {}).get("worktrees", [])]
        origins: dict[str, str] = dict((adopt or {}).get("origins") or {})
        non_git: list[str] = list((adopt or {}).get("non_git") or [])
        remote_dirs: list[str] = list((adopt or {}).get("remote_dirs") or [])
        busy_main = self.in_main.get(card.project)
        need_parallel = bool(not adopt and busy_main and busy_main != card.ref and busy_main in self.current)

        tried_hosts: set[str] = set()
        if not adopt and (call := _forgetting.get(card.ref)):
            await asyncio.wait([call])         # it may be removing the very worktree we're about to ask for
        while is_remote and not adopt:
            try:
                origins, non_git = await remote.sync_to_remote(host, rel_folders)
                prep = await remote.prepare_remote_work(host, card.project, card.ref, rel_folders, origins, need_parallel)
                if not prep.get("ok"):
                    raise RuntimeError(prep.get("error") or "remote prepare failed")
                remote_dirs = [str(d) for d in (prep.get("dirs") or [])]
                worktrees = [(Path(a), Path(b)) for a, b in (prep.get("worktrees") or [])]
                break
            except Exception as e:
                tried_hosts.add(host)
                if host in rhosts:
                    remote.mark_node_offline(host)
                if not board.pinned_to(card):
                    fallback = await self._resolve_host(card, fresh=True, exclude=tried_hosts)
                    if fallback and fallback != host:
                        log.warning("%s: remote prepare on %s failed (%s), falling back to %s",
                                    card.ref, host, e, fallback)
                        prev_host = host
                        host = fallback
                        self.hosts[card.ref] = host
                        is_remote = host != NODE_NAME and host in (*rhosts, "mac")
                        rel_folders = proj_folders if is_remote else []
                        await self._write(card, note=f"starting on {host} ({prev_host} offline)",
                                          log_lines=[f"{prev_host} unavailable ({str(e)[:120]}); running on {host}"])
                        continue
                log.warning("%s: remote prepare on %s failed, back to queue: %s", card.ref, host, e)
                await self._write(card, jarvis="Queued", note=f"waiting: {host} unavailable ({str(e)[:160]})")
                self.finished[card.ref] = time.monotonic()
                self.hosts.pop(card.ref, None)
                return

        if is_remote:
            if not worktrees:
                self.in_main[card.project] = card.ref
            session_key = f"{card.project}#{card.ref}@{host}"
        else:
            if not adopt:
                dirs = await self._ensure_local_repos(card, need_parallel)
            if need_parallel:
                try:
                    for d in dirs:
                        repo = await asyncio.to_thread(git_root, d)
                        if repo and all(r != repo for r, _ in worktrees):
                            worktrees.append((repo, await asyncio.to_thread(add_worktree, repo, card.ref)))
                except Exception as e:
                    log.warning("%s: no worktree, back to the queue: %s", card.ref, e)
                    for repo, wt in worktrees:
                        await asyncio.to_thread(remove_worktree, repo, wt, card.ref)
                    await self._write(card, jarvis="Queued", note=f"waiting: couldn't make its own worktree ({str(e)[:200]})")
                    self.finished[card.ref] = time.monotonic()
                    self.hosts.pop(card.ref, None)
                    return
            elif not worktrees:
                self.in_main[card.project] = card.ref

            def in_tree(d: Path) -> Path:
                for repo, wt in worktrees:
                    if d == repo or repo in d.parents:
                        return wt / d.relative_to(repo)
                return d
            dirs = [in_tree(d) for d in dirs]
            session_key = f"{card.project}#{card.ref}"

        self.current[card.ref] = card
        self.started[card.ref] = time.time()

        def engine_session_key(engine: str) -> str:
            return session_key if engine == JARVIS_ENGINE else f"{session_key}:{engine}"

        def make_cmd(prompt: str, engine: str) -> list[str]:
            if engine == "antigravity":
                cmd = [AGY_CLI, "-p", prompt, "--model", AGY_WORKER_MODEL,
                       "--output-format", "stream-json",
                       "--dangerously-skip-permissions"]
                for extra in dirs[1:]:
                    cmd += ["--add-dir", str(extra)]
                session = _load_sessions().get(engine_session_key("antigravity"))
                if session:
                    cmd += ["--conversation", session]
                return cmd

            cmd = ["claude", "-p", prompt, "--model", BRAIN_MODEL, "--settings", WORKER_SETTINGS,
                   "--setting-sources", "", "--strict-mcp-config",
                   "--output-format", "stream-json",
                   "--verbose", "--permission-mode", "bypassPermissions",
                   "--disallowedTools", *claudecli.DISALLOWED_TOOLS]
            for extra in dirs[1:]:
                cmd += ["--add-dir", str(extra)]
            session = _load_sessions().get(engine_session_key("claude"))
            if session:
                cmd += ["--resume", session]
            return cmd

        result, is_error, last_push, pending = "", False, 0.0, []
        if not adopt:
            take_added(card.ref)        # a fresh start reads the whole ticket, his additions in its log too
        decisions = await autoanswer.decisions_for(card) if card.employee else ""
        prompt = _worker_prompt(card, shots, decisions)
        if is_remote and host == "mac":
            prompt += _mac_worker_note(card)
        elif host in rhosts:
            prompt += _remote_worker_note(card, host)
        attempt = int((adopt or {}).get("attempt", 0))
        if worktrees:
            prompt += parallel_note(card.ref, worktrees)
        state = limit_state()
        if card.ref in state.get("refs", []) and not adopt:     # it was cut off by the usage limit: carry on
            eng = state.get("engine", "Claude")
            prompt += (f"\n\nNote: you already started this ticket and were stopped mid-work by the {eng} "
                       "usage limit and can go on now (on Claude or Gemini). Continue where you left off: check git status, your "
                       "branch and what's already done first, and don't redo finished steps.")
            state["refs"] = [r for r in state["refs"] if r != card.ref]
            USAGE_LIMIT.write_text(json.dumps(state))
        if not adopt and (stall_prev := _load_json(STALL_RECOVERIES).get(card.ref)):
            prev_step = stall_prev.get("step") or "unknown step" if isinstance(stall_prev, dict) else "unknown step"
            prev_mins = max(1, int(round(float(stall_prev.get("idle_s") or 0) / 60))) if isinstance(stall_prev, dict) else 1
            prompt += (
                f"\n\nNote: a previous worker run for this ticket stalled for {prev_mins} min on `{prev_step}` "
                "and Jarvis stopped it automatically to recover. Check `git status`, your branch, any existing "
                "worktree/changes, and what is already done first so you don't redo finished steps. If a command "
                "could hang (headless Chromium/Playwright, network request, dev server, or interactive prompt), "
                "wrap it in a strict `timeout 30` (or appropriate limit) and never leave hanging subprocesses."
            )
        rejected_until, paused, soft_pause = 0.0, 0.0, ""
        path = LOGS / f"{card.project}-{card.ref}.jsonl"
        cancelled = False
        start_failed: StartFailedOnHost | None = None
        remote_handle: RemoteWorkerProc | None = None
        last_handle: WorkerProc | None = None
        await asyncio.to_thread(accounts.reconcile_local, True)
        run_engine = str((adopt or {}).get("engine") or accounts.active_engine(JARVIS_ENGINE))
        worker_email = accounts.active_email() if run_engine == "antigravity" else ""
        self._record_worker_info(card.ref, run_engine, worker_email)
        account_switches = 0
        try:
            while True:
                bg: dict[str, str] = {}        # background tasks started in this run, still running
                cut: dict[str, str] = {}       # ...and ones killed before finishing
                stopped_on_purpose: set[str] = set()
                if is_remote:
                    if adopt:
                        replay_until = path.stat().st_size if path.exists() else 0
                        remote_off = int(adopt.get("remote_offset", 0))
                        if not remote_off and replay_until:
                            remote_off = replay_until
                        handle = RemoteWorkerProc(host, card.ref, int(adopt["pid"]), path, remote_off,
                                                  initial_idle=_adopt_idle(path, adopt))
                        adopt = None
                    else:
                        if not attempt:
                            path.unlink(missing_ok=True)
                            path.write_bytes(b"")
                        replay_until = -1
                        try:
                            start_res = await remote.start_remote_worker(host, {
                                "project": card.project,
                                "ref": card.ref,
                                "cwd": remote_dirs[0] if remote_dirs else "",
                                "add_dirs": remote_dirs[1:],
                                "prompt": prompt,
                                "engine": run_engine,
                                "claude_model": BRAIN_MODEL,
                                "session_id": _load_sessions().get(engine_session_key(run_engine), ""),
                                "attempt": attempt,
                                "app_chat": origin.get(card.ref).get("chat", ""),
                                "worktrees": [[str(a), str(b)] for a, b in worktrees],
                                "home": str(HERE),         # the prompt's Jarvis paths, made the target's own there
                            })
                        except Exception as e:
                            if board.pinned_to(card) or attempt:    # pinned, or already ran: a real failure
                                raise
                            raise StartFailedOnHost(f"{host}: {e}") from e
                        if not start_res.get("ok"):
                            raise RuntimeError(start_res.get("error") or f"failed starting worker on {host}")
                        _settle_owed(host, card.ref)     # the new entry replaced the old one there
                        remote_off = int(start_res.get("offset") or 0)
                        handle = RemoteWorkerProc(host, card.ref, int(start_res["pid"]), path, remote_off)
                        _set_worker(card.ref, {
                            "pid": handle.pid, "project": card.project, "log": str(path),
                            "offset": 0, "remote_offset": remote_off, "attempt": attempt,
                            "started": time.time(), "host": host, "engine": run_engine,
                            "remote_dirs": remote_dirs, "origins": origins, "non_git": non_git,
                            "worktrees": [[str(a), str(b)] for a, b in worktrees],
                        })
                    remote_handle = handle
                    stream = _follow_remote(path, handle, replay_until)
                else:
                    if adopt:                      # still running from before the restart: read its log from its start
                        offset, replay_until = int(adopt.get("offset", 0)), path.stat().st_size if path.exists() else 0
                        handle = WorkerProc(int(adopt["pid"]), initial_idle=_adopt_idle(path, adopt), entry=adopt)
                        adopt = None
                    else:
                        # detached (own session) and writing straight into its log, so a Jarvis restart doesn't
                        # kill it (ticket 2475b845); worker_progress reads the same file live
                        if not attempt:
                            path.unlink(missing_ok=True)
                        offset, replay_until = path.stat().st_size if attempt and path.exists() else 0, -1
                        # own systemd scope, so restarting jarvis.service doesn't kill it (ticket 7b8178cf)
                        wcmd, scope_env = workerscope.scoped_cmd(logmask.wrap(make_cmd(prompt, run_engine)), card.ref)
                        scope_unit = workerscope.unit_of(wcmd)
                        with path.open("ab") as out:
                            proc = await asyncio.create_subprocess_exec(
                                *wcmd, cwd=dirs[0], stdin=asyncio.subprocess.DEVNULL,
                                env={**hands.env(card.ref), **GIT_ENV, "JARVIS_APP_CHAT": origin.get(card.ref).get("chat", ""),
                                     **scope_env},
                                stdout=out, stderr=asyncio.subprocess.STDOUT, start_new_session=True)
                        handle = WorkerProc(proc.pid, proc)
                        _set_worker(card.ref, {"pid": proc.pid, "born": procid.identity(proc.pid),
                                               "project": card.project, "log": str(path),
                                               "offset": offset, "attempt": attempt, "started": time.time(),
                                               "host": NODE_NAME, "engine": run_engine, "scope": scope_unit,
                                               "worktrees": [[str(a), str(b)] for a, b in worktrees]})
                    stream = _follow(path, offset, handle, replay_until)
                last_handle = handle
                self.procs[card.ref] = handle
                async for line, replayed in stream:
                    event = parse_log_line(line)
                    if event is None:
                        continue
                    if isinstance(event.get("event"), str):
                        event_type = event.get("event")
                        if event_type == "init":
                            cid = event.get("conversation_id")
                            if cid:
                                _save_session(engine_session_key(run_engine), cid)
                        elif event_type == "step_update":
                            step = event.get("step_update", {})
                            cid = step.get("conversation_id")
                            if cid:
                                _save_session(engine_session_key(run_engine), cid)
                            stype = step.get("step_type")
                            if stype in ("tool", "tool_call"):
                                handle.end_by = 0.0
                                txt = _step_text(step)
                                handle.set_step(" ".join(txt.split()))
                                state = step.get("state")
                                if state == "ACTIVE" or (state is None and (not pending or pending[-1] != txt)):
                                    pending.append(txt)
                                elif state == "DONE" and (not pending or pending[-1] != txt):
                                    pending.append(txt)
                            elif stype in ("agent_response", "text"):
                                delta = (step.get("text") or step.get("text_delta") or "").strip()
                                if delta:
                                    handle.set_step("writing: " + " ".join(delta.split())[:80])
                        elif event_type == "result":
                            res = event.get("result", {})
                            cid = res.get("conversation_id")
                            if cid:
                                _save_session(engine_session_key(run_engine), cid)
                            is_error = res.get("status") != "SUCCESS"
                            result = (res.get("response", "") or res.get("error", "")) if is_error else \
                                keep_real_result(result, res.get("response", "") or res.get("error", ""))
                            if is_error and res.get("error") and res["error"] not in result:
                                # a cut-off reply hid the engine's error ("interrupted"), so the failure looked real
                                result = f"{result.rstrip()}\n\n(engine error: {res['error']})"
                            handle.set_step("finishing up")
                            handle.end_by = time.time() + BG_AFTER_RESULT if bg else 0.0
                        if replayed:
                            pending = []
                        if pending and time.monotonic() - last_push > 5:
                            await self._push_steps(card, pending)
                            pending, last_push = [], time.monotonic()
                        continue

                    if event.get("session_id"):
                        _save_session(engine_session_key(run_engine), event["session_id"])
                    kind = event.get("type")
                    if kind == "assistant":
                        handle.end_by = 0.0    # woken again (a background task ended): it's working, no deadline
                        for block in event["message"].get("content", []):
                            if block.get("type") == "tool_use":
                                txt = _step_text(block)
                                handle.set_step(" ".join(txt.split()))
                                pending.append(txt)
                                if block.get("name") == "TaskStop":
                                    args = block.get("input", {})
                                    stopped_on_purpose.add(str(args.get("task_id") or args.get("shell_id") or ""))
                            elif block.get("type") == "text" and block.get("text", "").strip():
                                handle.set_step("writing: " + " ".join(block["text"].split())[:80])
                                pending.append(workerview.SAID + workerview.say_text(block["text"]))
                    elif kind == "system" and event.get("subtype") == "init" and run_engine != "antigravity":
                        if (warn := claudecli.init_warning(BRAIN_MODEL, event, host)) and not replayed:
                            log.warning("worker %s: %s", card.ref, warn)
                            pending.append(warn)
                    elif kind == "system" and event.get("subtype") == "task_started":
                        bg[event.get("task_id", "")] = event.get("description", "")
                    elif kind == "system" and event.get("subtype") == "task_notification":
                        tid = event.get("task_id", "")
                        if tid in bg:
                            desc = bg.pop(tid)
                            if event.get("status") == "stopped" and tid not in stopped_on_purpose:
                                cut[tid] = desc
                    elif kind == "rate_limit_event":
                        info = event.get("rate_limit_info") or {}
                        if not replayed:
                            await usagewatch.report(info)      # 80% / used up: one note each (ticket e6e75d74)
                        if info.get("status") == "rejected":
                            rejected_until = float(info.get("resetsAt") or 0) or time.time() + LIMIT_FALLBACK
                    elif kind == "result":
                        is_error = bool(event.get("is_error"))
                        result = (event.get("result") or "") if is_error else keep_real_result(result, event.get("result") or "")
                        handle.set_step("finishing up")
                        # still alive only for its background work: that may finish it off shortly, but never
                        # keeps the slot (or a waiting restart) for hours, like a watcher for an evening post
                        handle.end_by = time.time() + BG_AFTER_RESULT if bg else 0.0
                    if replayed:
                        pending = []           # these steps were pushed before the restart
                    # push steps to Notion at most every 5 s
                    if pending and time.monotonic() - last_push > 5:
                        await self._push_steps(card, pending)
                        pending, last_push = [], time.monotonic()
                if handle.proc is not None:
                    try:
                        rc = await asyncio.wait_for(handle.proc.wait(), timeout=STALL_KILL_GRACE * 2)
                    except asyncio.TimeoutError:
                        handle.force_kill()
                        with contextlib.suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(handle.proc.wait(), timeout=STALL_KILL_GRACE)
                        rc = handle.proc.returncode if handle.proc.returncode is not None else -signal.SIGKILL
                else:                          # adopted: not our child, its exit code is unknown
                    rc = 0 if result else 1
                if pending:
                    await self._push_steps(card, pending)
                    pending = []
                if handle.stalled and not (result and not is_error) and card.ref not in self.stop_reasons and not handle.ended_late:
                    break
                if rc and not result:
                    is_error, result = True, f"Worker exited with code {rc}."
                unfinished = [d for d in [*bg.values(), *cut.values()] if d]
                paused = hit_limit(result, is_error, rejected_until, engine=run_engine)
                soft = self.limit_stops.pop(card.ref, None)
                if soft and not paused and not (result and not is_error):
                    paused, soft_pause = soft[0] or time.time(), soft[1]   # stopped at Claude's 80% (ticket b9f896e7)
                if paused and run_engine == "antigravity" and account_switches < 3:
                    sw = await accounts.handle_usage_limit(worker_email, resets_at=paused, reason="worker_quota")
                    if sw.switched:
                        account_switches += 1
                        self._clear_limit_hold()
                        if sw.newly_switched:
                            peers_note = f" (synced to {', '.join(sw.synced_nodes)})" if sw.synced_nodes else ""
                            note_msg = f"🔄 Usage limit reached on {sw.old_email or 'previous account'}; auto-switched to {sw.new_email}{peers_note}."
                            if usagewatch.sender:
                                with contextlib.suppress(Exception):
                                    await usagewatch.sender(note_msg)
                        await self._push_steps(card, [f"switched account to {sw.new_email}; continuing"])
                        attempt += 1
                        worker_email = sw.new_email
                        self._record_worker_info(card.ref, run_engine, worker_email)
                        prompt = (
                            f"Note: the previous account ({sw.old_email or 'previous'}) hit its usage limit and Jarvis "
                            f"switched to {sw.new_email}. Continue where you left off: check git status, your branch "
                            "and what's already done first, and don't redo finished steps."
                        )
                        result, is_error, rejected_until, paused = "", False, 0.0, 0.0
                        continue
                    if sw.fallback_engine == "claude":
                        account_switches += 1
                        self._clear_limit_hold()
                        if sw.fallback_activated and usagewatch.sender:
                            peers_note = f" (synced to {', '.join(sw.synced_nodes)})" if sw.synced_nodes else ""
                            at = usagewatch._day(sw.earliest_reset) if sw.earliest_reset else "reset"
                            with contextlib.suppress(Exception):
                                await usagewatch.sender(
                                    f"🔄 All Antigravity accounts hit their quota limit; falling back to Claude until {at}{peers_note}."
                                )
                        await self._push_steps(card, ["all Antigravity accounts limited; falling back to Claude and continuing"])
                        attempt += 1
                        run_engine = "claude"
                        worker_email = ""
                        self._record_worker_info(card.ref, run_engine, worker_email)
                        prompt = (
                            _worker_prompt(card, shots, decisions)
                            + (parallel_note(card.ref, worktrees) if worktrees else "")
                            + "\n\nNote: Antigravity accounts hit their quota limit mid-work and Jarvis switched this task "
                            "to Claude. Continue where the previous attempt left off: check git status, your branch, and "
                            "what's already done first, and don't redo finished steps."
                        )
                        result, is_error, rejected_until, paused = "", False, 0.0, 0.0
                        continue
                    if sw.earliest_reset:
                        paused = sw.earliest_reset
                if (result and not is_error and not paused and rc >= 0 and card.ref not in self.stop_reasons
                        and (added := take_added(card.ref))):
                    # he added to the ticket while it ran: carry on in the same session with it
                    attempt += 1
                    log.info("%s: %d addition(s) from Sanjar arrived while it worked, continuing", card.ref, len(added))
                    await self._push_steps(card, ["continuing with what Sanjar added while it worked"])
                    prompt, result = added_prompt(added), ""
                    continue
                if handle.ended_late and result:   # it had finished: don't resume it for its leftover watcher
                    log.info("%s: finished, but background work was still running %d min later: stopped it (%s)",
                             card.ref, BG_AFTER_RESULT // 60, "; ".join(unfinished[:6]))
                    result += (f"\n\nNote: background work was still running {BG_AFTER_RESULT // 60} min after "
                               "the final answer, so Jarvis stopped it: " + "; ".join(unfinished[:6] or ["?"]))
                    if unfinished and reports.loop_tag(card.title):
                        # a loop's next step hangs on this one's real result: not Done, it continues (ticket 745e8253)
                        is_error, result = True, f"{LOOP_CUT_OFF}: " + result[-400:]
                    break
                if (is_error or paused or not unfinished or attempt >= MAX_CONTINUES or rc < 0
                        or card.ref in self.stop_reasons):
                    if unfinished and not is_error:
                        result += ("\n\nNote: background work was still unfinished after "
                                   f"{attempt} continuation(s): " + "; ".join(unfinished[:6]))
                        if reports.loop_tag(card.title):
                            is_error, result = True, f"{LOOP_CUT_OFF}: " + result[-400:]
                    break
                # the turn ended while sub-agents / background commands were running: they were
                # killed, so the ticket isn't done. Resume the same session and finish them.
                attempt += 1
                log.info("%s: %d background task(s) cut off, continuing (%d/%d)",
                         card.ref, len(unfinished), attempt, MAX_CONTINUES)
                await self._push_steps(card, [f"continuing: {len(unfinished)} background task(s) "
                                              "were cut off when the turn ended"])
                prompt = ("Your turn ended while background work you started was still running, so it was "
                          "stopped before finishing: " + "; ".join(f'"{d}"' for d in unfinished[:10]) +
                          ". The ticket is not done yet. Finish that work now yourself: run those agents or "
                          "commands again in the foreground (not in the background), or do the steps "
                          "directly, wait for everything to complete, check the results, merge into dev as "
                          "the rules say, and only then give your final summary.")
                result = ""
        except asyncio.CancelledError:
            cancelled = True                   # Jarvis is stopping: the worker keeps running, the next Jarvis adopts it
            raise
        except StartFailedOnHost as e:
            start_failed = e                   # not a failure of the work: another server can take the ticket
            is_error, result = True, f"Worker crashed: {e}"
        except Exception as e:
            log.exception("worker crashed for %s", card.ref)
            is_error, result = True, f"Worker crashed: {e}"
        finally:
            # the slot is always given back, whatever fails below: a failed write here once left a finished
            # ticket "working" for hours and blocked its board (ticket 9304deae)
            self.procs.pop(card.ref, None)
            self.hosts.pop(card.ref, None)
            self.worker_info.pop(card.ref, None)
            if self.in_main.get(card.project) == card.ref:
                self.in_main.pop(card.project, None)
            stopped = self.stop_reasons.pop(card.ref, None)
            requeued = False
            quiet_stop = card.ref in self.quiet_stops
            was_paused = card.ref in self.paused_refs
            self.paused_refs.discard(card.ref)
            self.quiet_stops.discard(card.ref)
            self.limit_stops.pop(card.ref, None)
            self.current.pop(card.ref, None)
            self.started.pop(card.ref, None)
            if stopped is not None:          # stopped on purpose: off the queue, not "Failed"
                self.finished[card.ref] = time.monotonic()
            if not cancelled:
                if is_remote:                  # noted before we forget it, so no restart in between can lose it
                    release = {"pid": remote_handle.pid if remote_handle else 0,
                               "stop": bool(remote_handle and remote_handle.returncode is None),
                               "park": stopped is not None}
                    _owe_cleanup(host, card.ref, **release)
                if last_handle:
                    self._ended[card.ref] = last_handle.pid      # _work forgets it when all is written
                else:
                    _set_worker(card.ref, None)
                try:
                    if is_remote:
                        clean = await _release_remote(host, card.ref, **release)
                        kept = list(clean.get("kept") or [])
                        if remote_handle and remote_handle.remote_shots:
                            await remote.download_remote_shots(host, card.ref, remote_handle.remote_shots, shots)
                        await remote.sync_from_remote(host, rel_folders, origins, non_git)
                        with contextlib.suppress(Exception):
                            await remote.sync_hosted_dns(host)
                    else:
                        await asyncio.to_thread(hands.stop_owner, card.ref)   # nothing of it controls the Mac any more
                        await close_chrome_of(card.ref)          # the Chrome windows it opened for this ticket
                        kept = [why for repo, wt in worktrees
                                if (why := await asyncio.to_thread(remove_worktree, repo, wt, card.ref))]
                        if stopped is not None and not worktrees:       # it worked in the main checkout (ticket b874cfda)
                            roots = {r for d in dirs if (r := await asyncio.to_thread(git_root, d))}
                            for repo in sorted(roots):
                                if note := await asyncio.to_thread(parkwork.park_unfinished, repo, card.ref):
                                    kept.append(note)
                except Exception as e:
                    kept = [f"cleanup failed: {e}"]
                if kept:
                    log.warning("%s: %s", card.ref, "; ".join(kept))
                    result += "\n\nNote: " + "; ".join(kept)
            if stopped is not None:
                _forget_stopped_ticket(card.ref, was_paused)
                counts = _load_json(STALL_RECOVERIES)
                if counts.pop(card.ref, None) is not None:
                    with contextlib.suppress(OSError):
                        STALL_RECOVERIES.write_text(json.dumps(counts))
                try:
                    # Queue pressed while the cleanup above was still running: the app allowed it (the worker had
                    # left the running list), and unqueueing now would erase it (ticket ddbe72aa)
                    live = await board.find(card.ref)
                    if live and (live.jarvis or "").lower() == "queued":
                        requeued = True
                    else:
                        await board.unqueue(card, f"stopped: {stopped}")
                except Exception:
                    pass          # the board may still read Queued: the "just finished" mark keeps holding it
                else:
                    # it is off the queue for real, so queueing it again is Sanjar's choice: start at once, not
                    # after the 120 s "just finished" guard (ticket 49e69825)
                    self.finished.pop(card.ref, None)
        if stopped is not None:
            log.info("%s stopped: %s%s", card.ref, stopped, " (queued again meanwhile: kept)" if requeued else "")
            if requeued:
                return                    # Sanjar's own Queue press stands; it starts at once (finished mark cleared)
            if quiet_stop:      # the tool result already tells the brain, and its reply is Sanjar's one answer
                return
            if was_paused:
                await self.notify(card, "stopped", f"Paused the worker ({stopped}). It's off the queue; "
                                                   "queue it again to continue where it stopped.", [])
                return
            await self.notify(card, "stopped", f"Stopped the worker ({stopped}). It's off the queue; "
                                               "queue it again to start over.", [])
            return

        if start_failed is not None:
            # the node couldn't even start it (unreachable, host key refused...): it never ran, so put it back in
            # the queue with that node marked offline and the next tick picks another server (ticket 386ccd1b)
            remote.mark_node_offline(host)
            counts = _load_json(REQUEUED)
            n = counts.get(card.ref, 0) + 1
            if n <= MAX_START_REQUEUES:
                counts[card.ref] = n
                with contextlib.suppress(OSError):
                    REQUEUED.write_text(json.dumps(counts))
                await self._write(card, jarvis="Queued", note=f"queued again: couldn't start on {host}",
                                  log_lines=[f"Queued again, to run on another server: {str(start_failed)[:200]} ({n})"])
                log.warning("%s: start failed on %s, re-queued for another server: %s", card.ref, host, start_failed)
                return

        if last_handle and last_handle.stalled and not (result and not is_error) and not last_handle.ended_late:
            _drop_ticket_sessions(card.ref)
            await self._recover_stalled(card, last_handle)
            return

        if (is_remote and remote_handle and remote_handle.interrupted and not paused
                and not (result and not is_error)):
            # the node agent restarted and took the worker with it: put the ticket back, don't report a failure
            counts = _load_json(REQUEUED)
            n = counts.get(card.ref, 0) + 1
            if n <= MAX_REQUEUES:
                counts[card.ref] = n
                with contextlib.suppress(OSError):
                    REQUEUED.write_text(json.dumps(counts))
                reason = f"{host} restarted while its worker ran"
                await self._write(card, jarvis="Queued", note=f"queued again: {reason}",
                                  log_lines=[f"Queued again: {reason} ({n}/{MAX_REQUEUES})"])
                log.info("%s: re-queued (%s; %d/%d)", card.ref, reason, n, MAX_REQUEUES)
                return

        if paused:
            await self._pause_for_limit(card, paused, result, engine=run_engine, soft=soft_pause)
            return
        if await self._handed_over(card, host, result):
            return

        photos = sorted(shots.glob("*.png"))
        question = ""
        handoffs: list[str] = []
        held = showfirst.is_held(card.ref)      # Sanjar asked to see the result first: handoffs are filed but parked until he replies
        if card.employee:             # work outside its part goes to the lead, who files and assigns it
            result, handoffs = employees.split_handoffs(result)
            await self._file_handoffs(card, handoffs)
        lines = result.strip().splitlines()
        if lines and lines[-1].strip().upper().startswith(NEEDS_ME):
            question = needs_me_question(lines[-1])
        elif not is_error:
            question = blocked_question(result)   # safety net: it waits on Sanjar but didn't say so
        if held and not question and not is_error:      # the result itself goes to him and the ticket waits on his reply
            question = f"The result you asked to see first is ready; nothing is built or started until you reply.\n\n{result.strip()[-1500:]}"
        status, kind = ("Needs me", "needs_me") if question else ("Failed", "failed") if is_error else ("Done", "done")
        if status == "Done" and (unmet := unmet_done_when(result)):
            status, kind = "Failed", "failed"       # not finished: never Done on its own tests (ticket f8241bf7)
            result += f"\n\nNot closed as Done: its worker says this is not met or not checked: {unmet}"
        if question and await self._auto_answer(card, question, result):
            return
        if question and card.employee:     # the lead couldn't settle it: Sanjar hears the lead, not the employee's text
            question = await autoanswer.lead_words(card, question)
        if status == "Done":
            st = restartwait.state(RESTART_TICKETS, card.ref)
            if st == "waiting":
                # its worker only scheduled the restart: Done comes when the restart really happened (ticket 68ca829b)
                await self._write(card, jarvis="Waiting", note="waiting for the restart to happen",
                                  log_lines=[f"Waiting for the restart (it is scheduled, not done yet): {result[-1500:]}"])
                self.finished[card.ref] = time.monotonic()
                log.info("%s: worker finished, waiting for its restart", card.ref)
                return
            if st == "done" and (why := restartwait.detail(RESTART_TICKETS, card.ref)):
                result = f"{result}\n\nNote: {why}." if result else f"Note: {why}."
        restartwait.forget(RESTART_TICKETS, card.ref)
        if status == "Failed":
            cause = passing_cause(result)
            if not cause and not await asyncio.to_thread(online):
                cause = "the network was down"
            if cause and await self._retry(card, cause, result):
                return
            tries = _load_json(RETRIED).get(card.ref, 0)
            if cause and tries:
                result += f"\n\nNote: it failed because {cause} and was already queued again {tries} time(s)."
        if status == "Done":
            _drop_ticket_sessions(card.ref)
            grants.revoke(card.ref)          # a permission covers one ticket's work, not later ones
            await gitsync.auto_sync_project(card.project)
        await self._write(card, jarvis=status, note=question or result[-1900:],
                          stage="done" if status == "Done" else None, log_lines=[f"Jarvis {status}: {result[-1800:]}"])
        self.finished[card.ref] = time.monotonic()   # don't re-pick it while the board catches up
        for path in (REQUEUED, RETRIED, STALL_RECOVERIES) if status != "Failed" else (REQUEUED,):
            counts = _load_json(path)
            if counts.pop(card.ref, None) is not None:   # it finished: earlier restarts / retries don't count any more
                path.write_text(json.dumps(counts))
        log.info("%s %s", card.ref, status)
        if status == "Done":
            reviewlog.record(card, result)       # the Code Reviewer's page keeps the full report (ticket 14a4ca39)
        if status == "Done" and autoreview.silent(card, result):
            log.info("%s: clean automatic review, Sanjar is told nothing", card.ref)
        else:
            await self.notify(card, kind, question or result, photos)
        if status == "Done":
            # after Sanjar has the result: the Code Reviewer's background review must never delay it (ticket c015af84)
            try:
                await autoreview.after_done(card, result)
            except Exception:
                log.exception("%s: queueing its automatic review failed", card.ref)

    async def _handed_over(self, card: Ticket, ran_on: str, result: str) -> bool:
        """If a ticket was reassigned to another host, put it back in the queue for that machine (not Done/Needs me).
        Server workers cannot reassign non-Mac project tickets onto the Mac (ticket 6400d7a2)."""
        now = localboard.get(card.ref) if localboard.is_local_page(card.page_id) else None
        to = board.pinned_to(now) if now else ""
        if not to or to == ran_on:
            return False
        if to == "mac" and board.project_host(card.project) != "mac" and board.pinned_to(card) != "mac":
            log.warning("%s: worker on %s tried to move non-Mac project %s to the Mac; ignoring",
                        card.ref, ran_on, card.project)
            with contextlib.suppress(Exception):
                localboard.set_fields(card.ref, host=board.pinned_to(card))
            return False
        await self._write(card, jarvis="Queued", note=f"sent to {board.host_label(to)} by its worker on {ran_on}",
                          stage="todo", log_lines=[f"Sent to {board.host_label(to)} by its worker on {ran_on}: "
                                                   f"{result.strip()[-1500:]}"])
        self.finished[card.ref] = time.monotonic()
        log.info("%s: its worker on %s sent it to %s, queued again", card.ref, ran_on, to)
        return True

    @staticmethod
    def _clear_limit_hold() -> None:
        state = limit_state()
        if "until" in state:
            state.pop("until", None)
            USAGE_LIMIT.write_text(json.dumps(state))

    @staticmethod
    def _hold_since() -> float:
        """When the current usage-limit hold began (older holds without set_at: when the file was written)."""
        state = limit_state()
        if state.get("set_at"):
            return float(state["set_at"])
        try:
            return USAGE_LIMIT.stat().st_mtime
        except OSError:
            return time.time()

    async def _pause_for_limit(self, card: Ticket, until: float, result: str, engine: str = "", soft: str = ""):
        """The usage limit stopped this worker: back to Queued (not Failed), no new starts until the
        reset, then it continues in the same session (Sanjar, 2026-11-04: "when reset we should make
        them continue"). soft: Jarvis stopped it at Claude's 80% mark (ticket b9f896e7): "pause" = until Claude
        resets or Gemini frees up, "gemini" = to go on with Gemini right away. _claude_pause_hold holds the queue
        (or not) and tells Sanjar, so no hard hold and no note here."""
        if soft:
            state = limit_state()
            state["refs"] = sorted(set(state.get("refs", [])) | {card.ref})
            state["engine"] = "Claude"
            USAGE_LIMIT.write_text(json.dumps(state))
            at = usagewatch._day(until)
            pct = f"{usagewatch.PAUSE_AT:.0%}"
            if soft == "gemini":
                note = f"moved to Gemini: Claude usage reached {pct}"
                line = f"Moved: Claude's usage reached {pct}, so Jarvis stopped the worker; it goes on with Gemini."
            else:
                note = f"paused: Claude usage reached {pct}; continues after {at} or when Gemini is free"
                line = (f"Paused: Claude's usage reached {pct} and no Gemini account was free, so Jarvis stopped the "
                        f"worker. It continues by itself after {at}, or sooner on Gemini if an account frees up.")
            await self._write(card, jarvis="Queued", note=note, log_lines=[line])
            self.finished[card.ref] = time.monotonic()
            log.info("%s: stopped at Claude's %s mark (%s)", card.ref, pct, note)
            return
        eff = engine or accounts.active_engine(JARVIS_ENGINE)
        engine_name = "Gemini" if eff == "antigravity" or ("quota" in (result or "").lower() and eff == "antigravity") else "Claude"
        state = limit_state()
        state["until"] = max(float(state.get("until") or 0), until)
        state.setdefault("set_at", time.time())          # readings after this can end the hold early
        state["refs"] = sorted(set(state.get("refs", [])) | {card.ref})
        state["engine"] = engine_name
        first = time.time() - float(state.get("told") or 0) > 3600
        if first:
            state["told"] = time.time()
        USAGE_LIMIT.write_text(json.dumps(state))
        at = time.strftime("%H:%M", time.localtime(state["until"]))
        await self._write(card, jarvis="Queued", note=f"paused by the {engine_name} usage limit; continues after {at}",
                          log_lines=[f"Paused: the {engine_name} usage limit stopped the worker ({result.strip()[-200:]}). "
                                     f"It continues by itself after {at}."])
        self.finished[card.ref] = time.monotonic()
        log.info("%s: paused by the %s usage limit until %s", card.ref, engine_name, at)
        if first and not usagewatch.recently_hit():      # one note per limit; usagewatch may have told him already
            await self.notify(card, "paused", f"The {engine_name} usage limit stopped the workers. They're back in the "
                                              f"queue and continue by themselves after {at}.", [])

    async def _file_handoffs(self, card: Ticket, items: list[str]) -> list:
        """An employee's `HANDOFF:` lines: work the ticket needs outside its part. The lead files each as a queued
        ticket for the employee who fits (employees.pick, never the one who handed it over) and never leaves it undone or asks Sanjar (ticket 5e6b4fcc)."""
        made = []
        filed = json.loads(HANDOFFS_FILED.read_text()) if HANDOFFS_FILED.exists() else {}
        open_titles: dict[str, list[str]] = {}

        async def titles_for(project: str) -> list[str]:     # the open tickets of the board the item goes to
            if project not in open_titles:
                open_titles[project] = [card.title]
                try:
                    open_titles[project] += [t.title for t in await board.all_tickets(project) if board.comparable(t)]   # open or done in the last few days
                except Exception as e:
                    log.warning("%s: couldn't read the %s board to compare handoffs: %r", card.ref, project, e)
            return open_titles[project]

        for item in items[:5]:
            project = _handoff_project(item, card.project)
            if why := employees.unfiled_reason(item, await titles_for(project)):    # a note, not work, or an open ticket already says it
                log.info("%s: handoff not filed (%s): %s", card.ref, why, item[:80])
                continue
            if item in filed.get(card.ref, []):      # the lead re-queued the ticket and it reran: don't file it twice
                continue
            # who gets it comes from the item alone: the added sentence names the finder ("researcher" holds the
            # keyword "research") and the finder is never chosen again (ticket 3100bd6e)
            who = employees.pick(_handoff_title(item), item, exclude=card.employee)
            where = "" if project == card.project else f" (it said it is for the {project} project)"
            text = (f"Needed by ticket {card.ref} \"{card.title}\", outside the part of the {card.employee} who found it, "
                    f"so the lead files it here{where}.\n\n{item}")
            try:
                made.append(await board.add_ticket(project, _handoff_title(item), text,
                                                   f"{card.employee} via the lead", queued=True, employee=who,
                                                   prev=card.ref if project == card.project else "",
                                                   host=board.named_host(item)))
                filed.setdefault(card.ref, []).append(item)
                HANDOFFS_FILED.write_text(json.dumps(filed))
                log.info("%s: handoff filed as %s", card.ref, made[-1].ref)
            except Exception as e:
                log.warning("%s: couldn't file handoff %r: %r", card.ref, item[:60], e)
        return made

    async def _mark_show_first(self, card: Ticket) -> None:
        """Sanjar asked to see this ticket's result first: hold it until he replies (core/showfirst.py, ticket ec9db1d8)."""
        try:
            if localboard.is_local(card.project):
                text = f"{card.title}\n{localboard.details(card.ref)['text']}"
            else:
                text = f"{card.title}\n" + "\n".join(await board.body_lines(card.page_id))
            if showfirst.mark(card.ref, text, card.project):
                log.info("%s: Sanjar wants to see the result first; no automatic go-ahead or follow-up until he replies", card.ref)
        except Exception as e:
            log.warning("%s: couldn't check whether he wants to see it first: %r", card.ref, e)

    async def _auto_answer(self, card: Ticket, question: str, result: str) -> bool:
        """A worker's question goes to Jarvis first (core/autoanswer.py): he answers it and re-queues the
        ticket (nothing sent to Sanjar), or, if it truly needs Sanjar, tells him in plain words.
        False = Jarvis couldn't handle it: send the worker's question to Sanjar as before."""
        if not autoanswer.enabled(card.project, card.employee):
            return False
        if showfirst.is_held(card.ref):      # he asked to see it first: only he can say go (ticket ec9db1d8)
            ask = await autoanswer.lead_words(card, question)      # Jarvis presents the result in his own words
            await self._write(card, jarvis="Needs me", note=ask[:1900],
                              log_lines=[f"Jarvis Needs me: {result[-1500:]}",
                                         f"Sanjar asked to see this first, so Jarvis did not answer; waiting for his reply: {ask}"])
            self.finished[card.ref] = time.monotonic()
            log.info("%s: Sanjar asked to see the result first; waiting for his reply", card.ref)
            await self.notify(card, "needs_me", ask, [])
            return True
        counts = json.loads(AUTO_ANSWERS.read_text()) if AUTO_ANSWERS.exists() else {}
        if counts.get(card.ref, 0) >= autoanswer.MAX_PER_TICKET and not autoanswer.is_permission(question, card):
            return False
        got = await autoanswer.answer(card, question, result)
        if not got:
            return False
        if got["needs_sanjar"]:            # truly his: Jarvis's plain words, not the worker's question
            ask = got["ask_sanjar"]
            await self._write(card, jarvis="Needs me", note=ask[:1900],
                              log_lines=[f"Jarvis Needs me: {result[-1500:]}", f"Jarvis checked it first; this needs Sanjar: {ask}"])
            self.finished[card.ref] = time.monotonic()
            log.info("%s: needs Sanjar after Jarvis looked: %s", card.ref, ask[:120])
            await self.notify(card, "needs_me", ask, [])
            return True
        reply, basis = got["answer"], got["basis"]
        counts[card.ref] = counts.get(card.ref, 0) + 1
        AUTO_ANSWERS.write_text(json.dumps(counts))
        await self._write(card, jarvis="Queued", note=f"answered by Jarvis: {reply}"[:1900],
                          log_lines=[f"Jarvis Needs me: {result[-1500:]}",
                                     f"Sanjar answered (Jarvis, on his behalf; basis: {basis}): {reply}"])
        # no self.finished mark: it should be picked again next, before later tickets in the queue
        # and no message to Sanjar: he asked to hear only what needs him (2026-11-04)
        log.info("%s: answered its question myself (%s), re-queued", card.ref, basis)
        return True

    async def _push_steps(self, card: Ticket, steps: list[str]):
        try:
            await board.update(card, note=workerview.note_text(steps[-1]))
            # the board gets plain sentences, never a raw command (it can hold secrets); the raw step stays internal
            await board.append_log(card.page_id, [workerview.log_line(f"• {s}") for s in steps])
        except Exception:
            log.warning("couldn't update steps on %s", card.ref)


def _handoff_project(item: str, default: str) -> str:
    """The board a handoff goes to: the known project it starts with ("In the Jarvis project, ..."), else the ticket's own."""
    m = re.match(r"\s*(?:in|for) (?:the )?(.+?) project\b", item, re.I)
    if m:
        for name in board.boards():
            if name.lower() == m.group(1).strip().lower():
                return name
    return default


async def close_project_tickets(project: str, why: str) -> list[Ticket]:
    """Take a stopped project's open tickets (Queued, Needs me, Failed) off Jarvis's queue. They stay on the
    board as they are (nothing is dropped), so queuing one again later is enough to go on."""
    closed = []
    for t in await board.all_tickets(project):
        if t.jarvis in ("Queued", "Needs me", "Failed"):
            await board.unqueue(t, f"closed: the project is stopped ({why}); queue it again if it's restarted")
            closed.append(t)
    if closed:
        log.info("%s is stopped: took %s off the queue", project, ", ".join(t.ref for t in closed))
    return closed


def clear_limit_hold() -> None:
    """Clear any queued usage-limit pause so workers resume on a newly switched engine or account."""
    Runner._clear_limit_hold()
