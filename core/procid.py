"""Is this pid still the process we started? (ticket ce881bd7)

A pid is only a slot number: once a worker is gone, the kernel hands its pid to any other program (always after a
reboot). An old workers.json / remote_workers.json entry then looked like a live worker, and stopping "it" would have
killed a stranger's process group. A process is its pid plus the moment it started, so entries keep `identity(pid)`
as "born" and every check compares it. The identity survives exec, so it is the same before and after `systemd-run
--scope` turns into the worker. Plain module, no imports from the rest of Jarvis: the restart script uses it too.
"""
import calendar
import os
import subprocess
import time
from pathlib import Path

PROC = Path("/proc")
SLACK = 60.0      # seconds: an entry's "started" is written just after its process started


def _linux_ticks(pid: int) -> int | None:
    """Clock ticks after boot when `pid` started (field 22 of /proc/<pid>/stat), None if it can't be read."""
    try:
        txt = (PROC / str(pid) / "stat").read_text()
        return int(txt[txt.rindex(")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _boot_id() -> str:
    try:
        return (PROC / "sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def _ps_lstart(pid: int) -> str:
    """The Mac has no /proc. In UTC, so a worker stays the same process when the laptop changes time zone."""
    try:
        r = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5,
                           env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return " ".join(r.stdout.split())


def identity(pid: int) -> str:
    """What tells this process from a later one with the same pid; "" when there is no such process."""
    if pid <= 0:
        return ""
    if (PROC / "self/stat").exists():
        ticks = _linux_ticks(pid)
        return "" if ticks is None else f"{_boot_id()}:{ticks}"
    return _ps_lstart(pid)


def started_at(pid: int) -> float:
    """When the process with this pid started (epoch seconds), 0.0 if unknown."""
    if pid <= 0:
        return 0.0
    if (PROC / "self/stat").exists():
        ticks = _linux_ticks(pid)
        if ticks is None:
            return 0.0
        try:
            uptime = float((PROC / "uptime").read_text().split()[0])
        except (OSError, ValueError, IndexError):
            return 0.0
        return time.time() - uptime + ticks / os.sysconf("SC_CLK_TCK")
    try:
        return float(calendar.timegm(time.strptime(_ps_lstart(pid), "%a %b %d %H:%M:%S %Y")))
    except ValueError:
        return 0.0


def reused(entry: dict) -> bool:
    """True when the entry's pid now belongs to another process than the one the entry is about. Entries written
    before "born" existed are judged by time: their process can't have started after the entry was written.
    False also when there is no such process at all: liveness is the caller's own check."""
    pid = int(entry.get("pid") or 0)
    if born := str(entry.get("born") or ""):
        now = identity(pid)
        return bool(now) and now != born
    started, wrote = started_at(pid), float(entry.get("started") or 0.0)
    return bool(started and wrote) and started > wrote + SLACK
