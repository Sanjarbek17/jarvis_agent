#!/usr/bin/env python3
"""Wait for this worker and any active workers/answers/calls on Namangan to finish,
then restart jarvis-node.service and (if it was running: not on a standby) jarvis.service cleanly."""
import contextlib
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from core import procid, restartwait  # noqa: E402  (plain module: tells the runner when this ticket's restart happened)
LOG = HERE / "var" / "logs" / "restart.log"
FLAG = HERE / "var" / "restart_pending"
TICKETS = HERE / "var" / "state" / restartwait.FILE_NAME   # ticket ref -> restart state (ticket 68ca829b)
WORKERS = HERE / "var" / "state" / "workers.json"
REMOTE_WORKERS = HERE / "var" / "state" / "remote_workers.json"
ANSWERING = HERE / "var" / "state" / "answering"
CGROUP_PROCS = Path("/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/jarvis.service/cgroup.procs")
NODE_CGROUP_PROCS = Path("/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/jarvis-node.service/cgroup.procs")

# Must exceed systemd's default TimeoutStopSec=90s so systemctl restart never aborts early.
SYSTEMCTL_RESTART_TIMEOUT = 120
NODE_HEALTH_TIMEOUT = 20.0
APP_HEALTH_TIMEOUT = 30.0
NODE_NAME = os.environ.get("JARVIS_NODE_NAME", "namangan").lower()
NODE_HEALTH_URL = f"http://127.0.0.1:{os.environ.get('JARVIS_NODE_PORT', '8780')}/health"
APP_HEALTH_URL = f"http://127.0.0.1:{os.environ.get('JARVIS_APP_PORT', '8790')}/api/health"


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n"
    with LOG.open("a") as f:
        f.write(line)


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            txt = stat.read_text()
            rp = txt.rfind(")")
            if rp != -1 and txt[rp + 2 : rp + 3] == "Z":
                return False
        except OSError:
            pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def cmdline(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode(errors="replace")
    except OSError:
        return ""


def parent_pid(pid: int) -> int:
    """Return the Linux PPID from /proc/<pid>/stat, or 0 if unavailable."""
    if pid <= 0:
        return 0
    try:
        txt = Path(f"/proc/{pid}/stat").read_text()
        rp = txt.rfind(")")
        if rp == -1:
            return 0
        fields = txt[rp + 2 :].split()
        return int(fields[1]) if len(fields) >= 2 else 0
    except (OSError, ValueError):
        return 0


def is_worker_cmdline(cmd: str) -> bool:
    """Return True if cmdline represents an agy or claude -p ticket worker. Jarvis's own chat brains are
    `claude -p` too, and stay alive while idle: only they read their messages from stdin (--input-format).
    Counting them as workers left a restart waiting for as long as the brain lived."""
    parts = cmd.strip().split()
    if not parts:
        return False
    exe = Path(parts[0]).name
    return exe in ("agy", "claude") and "-p" in parts[1:] and "--input-format" not in parts


def _load_json_dict(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def jarvis_main_pid() -> int:
    r = subprocess.run(
        ["systemctl", "--user", "show", "jarvis.service", "-p", "MainPID", "--value"],
        capture_output=True, text=True, timeout=10,
    )
    try:
        return int(r.stdout.strip() or "0")
    except ValueError:
        return 0


def resolve_cgroup_procs(unit: str = "jarvis.service") -> Path:
    fallback = NODE_CGROUP_PROCS if unit == "jarvis-node.service" else CGROUP_PROCS
    try:
        r = subprocess.run(
            ["systemctl", "--user", "show", unit, "-p", "ControlGroup", "--value"],
            capture_output=True, text=True, timeout=5,
        )
        cg = r.stdout.strip()
        if cg:
            return Path("/sys/fs/cgroup" + cg) / "cgroup.procs"
    except Exception:
        pass
    return fallback


def worker_entry_present(ref: str) -> bool:
    if not ref:
        return False
    if ref in _load_json_dict(WORKERS):
        return True
    return ref in _load_json_dict(REMOTE_WORKERS)


def _tracked_worker_pid(ref: str) -> int:
    if not ref:
        return 0
    remote = _load_json_dict(REMOTE_WORKERS).get(ref)
    if isinstance(remote, dict):
        rpid = int(remote.get("pid") or 0)
        if pid_alive(rpid) and not procid.reused(remote):
            return rpid
    local = _load_json_dict(WORKERS).get(ref)
    if isinstance(local, dict):
        host = (local.get("host") or NODE_NAME).lower()
        lpid = int(local.get("pid") or 0)
        if host == NODE_NAME and pid_alive(lpid) and not procid.reused(local):
            return lpid
    return 0


def resolve_worker_pid(my_ref: str, my_pid: int) -> int:
    """Resolve the actual worker PID (from state files or ancestor agy/claude process) instead of a subshell PID."""
    tracked = _tracked_worker_pid(my_ref)
    if tracked > 0:
        return tracked
    if my_pid <= 0 or not pid_alive(my_pid):
        return my_pid
    cmd = cmdline(my_pid)
    if cmd and not is_worker_cmdline(cmd):
        cur = my_pid
        seen: set[int] = set()
        for _ in range(16):
            if cur in seen:
                break
            seen.add(cur)
            ppid = parent_pid(cur)
            if ppid <= 1:
                break
            if pid_alive(ppid) and is_worker_cmdline(cmdline(ppid)):
                return ppid
            cur = ppid
    return my_pid


def busy_reason(jpid: int, calls: bool = True) -> str:
    # Workers (local and remote) run in their own systemd scopes and survive both restarts (ticket 7b8178cf): not waited
    # for. Only workers still inside a unit's cgroup (started before that change) would die, so wait for those.
    # 3. Any ticket worker process still inside jarvis.service or jarvis-node.service cgroup (KillMode=control-group)
    for unit in ("jarvis.service", "jarvis-node.service"):
        cgroup_procs = resolve_cgroup_procs(unit)
        if not cgroup_procs.exists():
            continue
        skip_pid = jpid if unit == "jarvis.service" else 0
        try:
            for raw in cgroup_procs.read_text().splitlines():
                if not raw.strip().isdigit():
                    continue
                pid = int(raw.strip())
                if pid == skip_pid or not pid_alive(pid):
                    continue
                if is_worker_cmdline(cmdline(pid)):
                    return f"worker process pid {pid} still in {unit} cgroup"
        except OSError:
            pass

    # 3. Active chat answer markers
    if ANSWERING.is_dir():
        now = time.time()
        for p in ANSWERING.iterdir():
            try:
                if p.is_file() and now - p.stat().st_mtime < 1200:
                    return f"chat answer active ({p.name})"
            except OSError:
                pass

    # 4. Active call or Mac task child processes
    if jpid > 0:
        r = subprocess.run(["ps", "-eo", "pid=,ppid=,args="], capture_output=True, text=True, timeout=10)
        for line in r.stdout.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) < 3:
                continue
            try:
                ppid = int(parts[1])
            except ValueError:
                continue
            args = parts[2]
            if ppid == jpid:
                if "Mac task" in args:
                    return "active Mac task child process"
                if calls and any(m in args for m in ("live phone call", "You joined the group voice chat")):
                    return "active call child process"

        if calls:
            # Journal check for active phone/app/group calls under this jarvis.py PID
            jr = subprocess.run(
                ["journalctl", "--user", "-u", "jarvis.service", f"_PID={jpid}", "--no-pager", "-o", "cat"],
                capture_output=True, text=True, timeout=15,
            )
            in_call = False
            in_group = False
            for line in jr.stdout.splitlines():
                if any(s in line for s in ("on the call", "on an app call", "Sanjar is calling, picking up")):
                    in_call = True
                elif "call finished" in line:
                    in_call = False
                if "in the group call of" in line:
                    in_group = True
                elif "left the group call of" in line:
                    in_group = False
            if in_call or in_group:
                return "active Telegram/app/group call in journal"

    return ""


def wait_http(url: str, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(1)
    return False


def restart_unit(unit: str, timeout: float = SYSTEMCTL_RESTART_TIMEOUT) -> bool:
    """Restart a systemd user unit, logging errors instead of crashing the safe-restart sequence."""
    try:
        subprocess.run(
            ["systemctl", "--user", "restart", unit],
            check=True, capture_output=True, text=True, timeout=timeout,
        )
        return True
    except subprocess.TimeoutExpired:
        log(f"ERROR: systemctl --user restart {unit} timed out after {timeout:.0f}s")
        return False
    except subprocess.CalledProcessError as e:
        err = (e.stderr or e.stdout or "").strip()
        log(f"ERROR: systemctl --user restart {unit} failed (rc={e.returncode}): {err[:300]}")
        return False
    except OSError as e:
        log(f"ERROR: systemctl --user restart {unit} could not start: {e}")
        return False


def unit_active(unit: str) -> bool:
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.stdout.strip() == "active"


UP_TO_DATE = ("pulled", "up_to_date", "pushed", "fast_forwarded")


def _short_head() -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(HERE), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def update_code() -> tuple[bool, str]:
    """Fast-forward this checkout to origin/dev before restarting (ff only, never forced), so the restart really
    loads the merged code: a worker merging on another node never updated this one (ticket 84d792f0).
    Returns (on_latest, text for the log)."""
    from core import gitsync
    try:
        status = gitsync.follow_dev(HERE)
    except Exception as e:
        status = f"error: {type(e).__name__}: {str(e)[:150]}"
    head = _short_head()
    if status in UP_TO_DATE:
        return True, f"code update: {status}, head={head}"
    return False, f"WARNING: code NOT updated ({status}), restarting on old code head={head}"


def _old_code_summary(code_note: str) -> str:
    detail = code_note.removeprefix("WARNING: ").strip()
    prefix = "code NOT updated ("
    marker = "), restarting on old code "
    if detail.startswith(prefix) and marker in detail:
        status, rest = detail[len(prefix):].split(marker, 1)
        return f"{NODE_NAME} stayed on old code ({status}, {rest})"
    return f"{NODE_NAME} stayed on old code: {detail}"


def _ticket_ref(my_ref: str) -> str:
    env_ref = os.environ.get("JARVIS_RESTART_TICKET", "").strip()
    if env_ref and env_ref not in restartwait.NOT_TICKETS:
        return env_ref
    return "" if my_ref in restartwait.NOT_TICKETS else my_ref


def report_to_ticket(ticket_ref: str, msg: str) -> None:
    """Append a warning to the originating ticket when a restart couldn't fast-forward to origin/dev."""
    board_script = HERE / "scripts" / "board.py"
    if not ticket_ref or not board_script.is_file():
        return
    try:
        r = subprocess.run(
            [sys.executable, str(board_script), "log", ticket_ref, msg],
            capture_output=True, text=True, timeout=15,
        )
        if r.returncode != 0:
            err = (r.stderr or r.stdout or "").strip()[:200]
            log(f"WARNING: could not log old-code warning to ticket {ticket_ref}: {err}")
    except (OSError, subprocess.SubprocessError) as e:
        log(f"WARNING: could not log old-code warning to ticket {ticket_ref}: {type(e).__name__}: {e}")


def parse_args(argv: list[str]) -> tuple[str, int, bool]:
    calls = True
    pos: list[str] = []
    for arg in argv:
        if arg == "--now-ish":
            calls = False
        else:
            pos.append(arg)
    my_ref = pos[0] if len(pos) >= 1 else ""
    my_pid = int(pos[1]) if len(pos) >= 2 else 0
    return my_ref, my_pid, calls


def main(argv: list[str] | None = None, **kwargs) -> int:
    """Run the restart and tell the runner the outcome, so the ticket is Done only once Jarvis really restarted."""
    raw_argv = sys.argv[1:] if argv is None else argv
    if "--update-only" in raw_argv:
        code_ok, code_note = update_code()
        print(code_note if code_ok else _old_code_summary(code_note))
        return 0 if code_ok else 1
    my_ref = parse_args(raw_argv)[0]
    ticket_ref = _ticket_ref(my_ref)
    restartwait.register(TICKETS, ticket_ref, NODE_NAME)
    ok, why = False, "the restart script crashed"
    try:
        code = _run(argv, **kwargs)
        warn = restartwait.detail(TICKETS, ticket_ref) if ticket_ref else ""
        if code == 0:
            ok, why = True, warn
        else:
            base = "the restart gave up or a service didn't restart (see var/logs/restart.log)"
            ok, why = False, f"{base}; {warn}" if warn else base
        return code
    finally:
        restartwait.finish(TICKETS, ticket_ref, ok, why)


def _run(
    argv: list[str] | None = None,
    *,
    self_exit_grace: float = 5.0,
    post_exit_cleanup_timeout: float = 60.0,
    poll_interval: float = 2.0,
) -> int:
    my_ref, given_pid, calls = parse_args(sys.argv[1:] if argv is None else argv)
    ticket_ref = _ticket_ref(my_ref)
    my_pid = resolve_worker_pid(my_ref, given_pid)
    if given_pid and my_pid != given_pid:
        log(f"scheduled safe restart on {NODE_NAME} after {my_ref or 'manual'} (pid {my_pid}, resolved from {given_pid})")
    else:
        log(f"scheduled safe restart on {NODE_NAME} after {my_ref or 'manual'} (pid {my_pid})")

    if my_ref and my_pid > 0:
        # Wait for this worker to exit and be cleared by runner / node_agent cleanup
        deadline_self = time.monotonic() + 600
        dead_since: float | None = None
        while time.monotonic() < deadline_self:
            alive = pid_alive(my_pid)
            present = worker_entry_present(my_ref)
            if not alive:
                if not present:
                    break
                if dead_since is None:
                    dead_since = time.monotonic()
                elif time.monotonic() - dead_since >= post_exit_cleanup_timeout:
                    log(
                        f"worker {my_ref} exited (pid {my_pid}); state entry still present "
                        f"after {post_exit_cleanup_timeout:.0f}s, continuing"
                    )
                    break
            else:
                dead_since = None
            time.sleep(poll_interval)
        if self_exit_grace > 0:
            time.sleep(self_exit_grace)
        log(f"worker {my_ref} exited; setting restart_pending and checking idle state")
    else:
        time.sleep(float(os.environ.get("JARVIS_RESTART_DELAY") or 0))   # the node agent that asked answers first
        log("setting restart_pending and checking idle state")

    try:
        FLAG.parent.mkdir(parents=True, exist_ok=True)
        FLAG.touch()
        end = time.monotonic() + 3 * 3600
        last_reason = ""
        while time.monotonic() < end:
            jpid = jarvis_main_pid()
            reason = busy_reason(jpid, calls=calls)
            if not reason:
                break
            if reason != last_reason:
                log(f"waiting before restart: {reason}")
                last_reason = reason
                FLAG.write_text(reason)
            time.sleep(5)
        else:
            log(f"gave up after 3h: still busy ({last_reason})")
            return 1

        # A standby node's jarvis.service is stopped on purpose: its node agent starts it only when every higher
        # node is gone. Restarting it here would start a second Jarvis next to the active one (ticket 470a5b11).
        jarvis_was_running = unit_active("jarvis.service")
        code_ok, code_note = update_code()
        log(code_note)
        reason = os.environ.get("RESTART_REASON", "restarted on request to load new code")
        if not code_ok:
            old_code_msg = _old_code_summary(code_note)
            reason = old_code_msg
            if ticket_ref:
                restartwait.set_detail(TICKETS, ticket_ref, old_code_msg)
                report_to_ticket(ticket_ref, old_code_msg)
        with contextlib.suppress(OSError):
            (HERE / "var" / "restart_reason").write_text(reason)
        log("idle; restarting jarvis-node.service")
        node_cmd_ok = restart_unit("jarvis-node.service", timeout=SYSTEMCTL_RESTART_TIMEOUT)
        node_ok = wait_http(NODE_HEALTH_URL, NODE_HEALTH_TIMEOUT)
        log(f"jarvis-node.service restart finished (cmd_ok={node_cmd_ok}, health_ok={node_ok})")

        if not jarvis_was_running:
            log("jarvis.service isn't running here (standby): left to jarvis-node, not started")
            return 0 if node_cmd_ok else 1
        log("restarting jarvis.service")
        app_cmd_ok = restart_unit("jarvis.service", timeout=SYSTEMCTL_RESTART_TIMEOUT)
        app_ok = wait_http(APP_HEALTH_URL, APP_HEALTH_TIMEOUT)
        new_pid = jarvis_main_pid()
        rev = subprocess.run(
            ["git", "-C", str(HERE), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
        log(f"jarvis.service restart finished (cmd_ok={app_cmd_ok}, new_pid={new_pid}, health_ok={app_ok}, head={rev})")
        return 0 if (node_cmd_ok and app_cmd_ok) else 1
    finally:
        FLAG.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
