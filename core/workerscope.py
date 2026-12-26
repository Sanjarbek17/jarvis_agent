"""Run a worker in its own transient systemd scope (tickets fe98fc59, 7b8178cf).

A child of jarvis.service / jarvis-node.service stays in that unit's cgroup even with start_new_session, so
`systemctl restart` (KillMode=control-group) kills every running worker. `systemd-run --scope` moves the process into
its own scope and execs the command (same pid), so the worker survives a restart of either unit and is adopted again.
Plain command when there is no systemd user session.
"""
import os
import shutil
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
