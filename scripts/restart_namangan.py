#!/usr/bin/env python3
"""Wait for this worker and any active workers/answers/calls on Namangan to finish,
then restart jarvis-node.service and (if it was running: not on a standby) jarvis.service cleanly."""
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
LOG = HERE / "var" / "logs" / "restart.log"
FLAG = HERE / "var" / "restart_pending"
WORKERS = HERE / "var" / "state" / "workers.json"
ANSWERING = HERE / "var" / "state" / "answering"
CGROUP_PROCS = Path("/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/jarvis.service/cgroup.procs")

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
    return CGROUP_PROCS


def worker_entry_present(ref: str) -> bool:
    try:
        data = json.loads(WORKERS.read_text())
        return ref in data
    except Exception:
        return False


def busy_reason(jpid: int, calls: bool = True) -> str:
    # 1. Active local workers in workers.json
    try:
        data = json.loads(WORKERS.read_text())
        for ref, info in data.items():
            host = (info.get("host") or NODE_NAME).lower()
            pid = int(info.get("pid") or 0)
            if host == NODE_NAME and pid_alive(pid):
                return f"local worker {ref} (pid {pid}) still active"
    except Exception:
        pass

    # 2. Any ticket worker process still inside jarvis.service cgroup (KillMode=control-group)
    cgroup_procs = resolve_cgroup_procs("jarvis.service")
    if cgroup_procs.exists():
        try:
            for raw in cgroup_procs.read_text().splitlines():
                if not raw.strip().isdigit():
                    continue
                pid = int(raw.strip())
                if pid == jpid or not pid_alive(pid):
                    continue
                cmd = cmdline(pid)
                if ("/agy " in cmd or "/claude " in cmd) and " -p " in cmd:
                    return f"worker process pid {pid} still in jarvis.service cgroup"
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


def main(argv: list[str] | None = None, *, self_exit_grace: float = 5.0) -> int:
    my_ref, my_pid, calls = parse_args(sys.argv[1:] if argv is None else argv)
    log(f"scheduled safe restart on {NODE_NAME} after {my_ref or 'manual'} (pid {my_pid})")

    if my_ref and my_pid > 0:
        # Wait for this worker to exit and be cleared by runner
        deadline_self = time.monotonic() + 600
        while time.monotonic() < deadline_self:
            if not pid_alive(my_pid) and not worker_entry_present(my_ref):
                break
            time.sleep(2)
        if self_exit_grace > 0:
            time.sleep(self_exit_grace)
        log(f"worker {my_ref} exited; setting restart_pending and checking idle state")
    else:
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
            time.sleep(5)
        else:
            log(f"gave up after 3h: still busy ({last_reason})")
            return 1

        # A standby node's jarvis.service is stopped on purpose: its node agent starts it only when every higher
        # node is gone. Restarting it here would start a second Jarvis next to the active one (ticket 470a5b11).
        jarvis_was_running = unit_active("jarvis.service")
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
