"""Run a worker in its own transient systemd scope (tickets fe98fc59, 7b8178cf).

A child of jarvis.service / jarvis-node.service stays in that unit's cgroup even with start_new_session, so
`systemctl restart` (KillMode=control-group) kills every running worker. `systemd-run --scope` moves the process into
its own scope and execs the command (same pid), so the worker survives a restart of either unit and is adopted again.
Plain command when there is no systemd user session.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path


def scoped_cmd(cmd: list[str], ref: str) -> tuple[list[str], dict]:
    extra: dict = {}
    sd = shutil.which("systemd-run")
    if not sd or not sys.platform.startswith("linux"):
        return cmd, extra
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if not Path(runtime_dir, "systemd").exists():
        return cmd, extra
    extra["XDG_RUNTIME_DIR"] = runtime_dir
    safe = "".join(c if c.isalnum() else "-" for c in ref)[:40]
    unit = f"jarvis-worker-{safe}-{int(time.time())}"
    return [sd, "--user", "--scope", "--quiet", "--collect", f"--unit={unit}", "--", *cmd], extra


# --- ending the scope with its worker (ticket a959d976) -------------------------------------------------------
# A transient scope lives as long as ANY process is in it, not just the worker. Test browsers a worker started and
# never closed (7 Chromes at ~4 cores each, 13 h, load 68 on 28 cores) kept the scope of a finished ticket running.
# So whoever sees a worker end stops its scope, and sweep() stops scopes whose worker is gone.
_PREFIX = "jarvis-worker-"


def unit_of(cmd: list[str]) -> str:
    """The scope unit name scoped_cmd put in `cmd` ('' for a plain command)."""
    for a in cmd:
        if a.startswith(f"--unit={_PREFIX}"):
            return a[len("--unit="):] + ".scope"
    return ""


def _systemctl(*args: str, timeout: float = 20.0):
    ctl = shutil.which("systemctl")
    if not ctl or not sys.platform.startswith("linux"):
        return None
    env = {**os.environ, "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"}
    try:
        return subprocess.run([ctl, "--user", *args], capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None


def stop(unit: str) -> bool:
    """Stop a worker scope (SIGTERM, then SIGKILL after systemd's timeout) with everything left in it. Only jarvis-worker
    scopes; never another unit. True when it was stopped."""
    if not unit or not unit.startswith(_PREFIX) or not unit.endswith(".scope") or "/" in unit:
        return False
    r = _systemctl("stop", unit)
    return bool(r and r.returncode == 0)


def _active_units() -> list[str]:
    r = _systemctl("list-units", f"{_PREFIX}*.scope", "--state=active", "--no-legend", "--plain")
    if not r or r.returncode != 0:
        return []
    return [ln.split()[0] for ln in r.stdout.splitlines() if ln.split() and ln.split()[0].startswith(_PREFIX)]


def _unit_of_pid(pid: int) -> str:
    try:
        for ln in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            leaf = ln.rsplit("/", 1)[-1]
            if leaf.startswith(_PREFIX) and leaf.endswith(".scope"):
                return leaf
    except OSError:
        pass
    return ""


def _live_units(state_dir: Path) -> set[str]:
    """Scopes of workers that are still running, from the runner's and the node agent's worker lists."""
    from . import procid
    keep: set[str] = set()
    for name in ("workers.json", "remote_workers.json"):
        try:
            data = json.loads((state_dir / name).read_text())
        except (OSError, ValueError):
            continue
        for w in (data.values() if isinstance(data, dict) else []):
            if not isinstance(w, dict):
                continue
            pid = int(w.get("pid") or 0)
            if pid > 0 and Path(f"/proc/{pid}").exists() and not procid.reused(w):
                keep.add(_unit_of_pid(pid) or str(w.get("scope") or ""))
    return keep


def sweep(state_dir: Path, min_age: float = 600.0, now: float | None = None) -> list[str]:
    """Stop every active worker scope that no running worker owns. A scope younger than `min_age` is left alone: its
    worker may not be in the list yet (the name ends with the start time)."""
    now = time.time() if now is None else now
    keep, stopped = _live_units(state_dir), []
    for unit in _active_units():
        try:
            started = float(unit[:-len(".scope")].rsplit("-", 1)[-1])
        except ValueError:
            continue
        if unit in keep or now - started < min_age:
            continue
        if stop(unit):
            stopped.append(unit)
    return stopped


def stop_if_ended(entry: dict | None) -> bool:
    """The worker in this workers.json-style entry has ended (or is being forgotten): stop its scope unless the worker
    itself still runs."""
    from . import procid
    w = entry or {}
    unit, pid = str(w.get("scope") or ""), int(w.get("pid") or 0)
    if not unit or (pid > 0 and Path(f"/proc/{pid}").exists() and not procid.reused(w)):
        return False
    return stop(unit)
