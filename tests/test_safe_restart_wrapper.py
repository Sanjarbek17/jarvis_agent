"""scripts/safe_restart_namangan.sh really schedules the restart, whatever the caller's cwd (ticket 21aaab29).

The documented `systemd-run --user ... .venv/bin/python scripts/restart_namangan.py` ran in $HOME and died
at once, so the afbdc95d fix never went live. Runs against a throwaway copy with a fake restart script."""
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "safe_restart_namangan.sh"


def _systemd_user_ok() -> bool:
    if not shutil.which("systemd-run"):
        return False
    r = subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True, text=True)
    return r.stdout.strip() in ("running", "degraded")


pytestmark = pytest.mark.skipif(not _systemd_user_ok(), reason="needs a systemd user session (Namangan)")


def _fake_root(tmp_path: Path, body: str) -> Path:
    root = tmp_path / "jarvis"
    (root / "scripts").mkdir(parents=True)
    (root / ".venv" / "bin").mkdir(parents=True)
    (root / "var" / "logs").mkdir(parents=True)
    shutil.copy(SCRIPT, root / "scripts" / SCRIPT.name)
    os.symlink(sys.executable, root / ".venv" / "bin" / "python")
    (root / "scripts" / "restart_namangan.py").write_text(body)
    return root


def _run(root: Path, unit: str, cwd: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ, JARVIS_RESTART_UNIT=unit, JARVIS_NO_FORWARD="1")
    return subprocess.run(["sh", str(root / "scripts" / SCRIPT.name), "t1", "123"],
                          cwd=cwd, env=env, capture_output=True, text=True, timeout=30)


def _stop(unit: str) -> None:
    subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True)
    subprocess.run(["systemctl", "--user", "reset-failed", unit], capture_output=True)


def test_schedules_from_any_cwd(tmp_path):
    root = _fake_root(tmp_path, (
        "import sys, time, pathlib\n"
        "log = pathlib.Path(__file__).resolve().parent.parent / 'var/logs/restart.log'\n"
        "log.open('a').write(f'scheduled safe restart on test after {sys.argv[1]} (pid {sys.argv[2]})\\n')\n"
        "time.sleep(20)\n"))
    unit = f"jarvis-wrapper-test-{uuid.uuid4().hex[:8]}.service"
    try:
        r = _run(root, unit, cwd=tmp_path)          # not the repo: like a worker in a worktree or $HOME
        assert r.returncode == 0, r.stderr
        assert "safe restart scheduled" in r.stdout
        assert "after t1 (pid 123)" in (root / "var/logs/restart.log").read_text()
        r2 = _run(root, unit, cwd=tmp_path)         # a second call while one waits: no error, no duplicate
        assert r2.returncode == 0 and "already waiting" in r2.stdout
    finally:
        _stop(unit)


def test_reports_failure_loudly(tmp_path):
    root = _fake_root(tmp_path, "raise SystemExit(2)\n")
    unit = f"jarvis-wrapper-test-{uuid.uuid4().hex[:8]}.service"
    try:
        r = _run(root, unit, cwd=tmp_path)
        assert r.returncode != 0
        assert "wrote nothing" in r.stderr
        # --collect: the failed unit doesn't linger and block the next restart under the same name
        st = subprocess.run(["systemctl", "--user", "is-failed", unit], capture_output=True, text=True)
        assert st.stdout.strip() != "failed"
    finally:
        _stop(unit)


def test_resolves_subshell_pid_to_enclosing_worker_pid(tmp_path):
    root = _fake_root(tmp_path, (
        "import sys, time, pathlib\n"
        "log = pathlib.Path(__file__).resolve().parent.parent / 'var/logs/restart.log'\n"
        "log.open('a').write(f'scheduled safe restart on test after {sys.argv[1]} (pid {sys.argv[2]})\\n')\n"
        "time.sleep(20)\n"))
    fake_agy = tmp_path / "agy"
    fake_agy.symlink_to(sys.executable)
    unit = f"jarvis-wrapper-test-{uuid.uuid4().hex[:8]}.service"
    env = dict(os.environ, JARVIS_RESTART_UNIT=unit, JARVIS_NO_FORWARD="1")
    child_code = (
        "import os, subprocess, sys\n"
        "print(f'WORKER={os.getpid()}', flush=True)\n"
        "r = subprocess.run(['sh', '-c', f'echo SUBSHELL=$$; sh {sys.argv[2]!r} t1 $$ --now-ish'], "
        "capture_output=True, text=True)\n"
        "print(r.stdout, end='')\n"
        "print(r.stderr, file=sys.stderr, end='')\n"
        "raise SystemExit(r.returncode)\n"
    )
    try:
        res = subprocess.run(
            [str(fake_agy), "-c", child_code, "-p", str(root / "scripts" / SCRIPT.name)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res.returncode == 0, res.stderr
        worker_line = [ln for ln in res.stdout.splitlines() if ln.startswith("WORKER=")][0]
        subshell_line = [ln for ln in res.stdout.splitlines() if ln.startswith("SUBSHELL=")][0]
        worker_pid = worker_line.split("=", 1)[1]
        subshell_pid = subshell_line.split("=", 1)[1]
        assert worker_pid != subshell_pid
        log_text = (root / "var/logs/restart.log").read_text()
        assert f"after t1 (pid {worker_pid})" in log_text
    finally:
        _stop(unit)


def test_also_schedules_on_the_node_that_runs_jarvis(tmp_path):
    """A worker on a standby node used to restart only that node, so the real Jarvis never restarted (4935730a)."""
    root = _fake_root(tmp_path, (
        "import sys, time, pathlib\n"
        "log = pathlib.Path(__file__).resolve().parent.parent / 'var/logs/restart.log'\n"
        "log.open('a').write(f'scheduled safe restart on test after {sys.argv[1]} (pid {sys.argv[2]})\\n')\n"
        "time.sleep(20)\n"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text("#!/bin/sh\necho '{\"ok\":true,\"active_holder\":\"holdernode\"}'\n")
    (bin_dir / "ssh").write_text(f"#!/bin/sh\necho \"$@\" > {tmp_path}/ssh_args\n")
    (bin_dir / "systemctl").write_text(
        "#!/bin/sh\n"
        "case \"$*\" in *is-active*jarvis.service*) echo inactive;; *) exec /usr/bin/systemctl \"$@\";; esac\n")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    unit = f"jarvis-wrapper-test-{uuid.uuid4().hex[:8]}.service"
    env = dict(os.environ, JARVIS_RESTART_UNIT=unit, PATH=f"{bin_dir}:{os.environ['PATH']}")
    env.pop("JARVIS_NO_FORWARD", None)
    try:
        r = subprocess.run(["sh", str(root / "scripts" / SCRIPT.name), "t1", "123"],
                           cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        assert "holdernode" in r.stdout
        args = (tmp_path / "ssh_args").read_text()
        assert "holdernode" in args and "safe_restart_namangan.sh" in args and "forwarded 0" in args
        assert "JARVIS_RESTART_TICKET=t1" in args
    finally:
        _stop(unit)


def test_asks_the_node_agent_when_ssh_to_the_holder_fails(tmp_path):
    """On andijon ssh to satira failed ("Host key verification failed"), so Jarvis kept its old code (bbe9f11e)."""
    root = _fake_root(tmp_path, (
        "import sys, time, pathlib\n"
        "log = pathlib.Path(__file__).resolve().parent.parent / 'var/logs/restart.log'\n"
        "log.open('a').write('scheduled safe restart on test\\n')\n"
        "time.sleep(20)\n"))
    (root / "scripts" / "ask_safe_restart.py").write_text(
        f"import sys\nopen({str(tmp_path / 'asked_args')!r}, 'w').write(' '.join(sys.argv[1:]))\nprint('asked', sys.argv[1])\n"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text("#!/bin/sh\necho '{\"active_holder\":\"holdernode\"}'\n")
    (bin_dir / "ssh").write_text("#!/bin/sh\necho 'Host key verification failed.' >&2\nexit 255\n")
    (bin_dir / "systemctl").write_text(
        "#!/bin/sh\n"
        "case \"$*\" in *is-active*jarvis.service*) echo inactive;; *) exec /usr/bin/systemctl \"$@\";; esac\n")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    unit = f"jarvis-wrapper-test-{uuid.uuid4().hex[:8]}.service"
    env = dict(os.environ, JARVIS_RESTART_UNIT=unit, PATH=f"{bin_dir}:{os.environ['PATH']}")
    env.pop("JARVIS_NO_FORWARD", None)
    try:
        r = subprocess.run(["sh", str(root / "scripts" / SCRIPT.name), "t1", "123"],
                           cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        assert "asked holdernode" in r.stdout and "WARNING" not in r.stderr
        assert (tmp_path / "asked_args").read_text() == "holdernode t1"
        (root / "scripts" / "ask_safe_restart.py").write_text("raise SystemExit(1)\n")
        r = subprocess.run(["sh", str(root / "scripts" / SCRIPT.name), "t1", "123"],
                           cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
        assert "could not schedule the restart on holdernode" in r.stderr
    finally:
        _stop(unit)


def test_wrong_node_name_still_reaches_the_holder(tmp_path):
    """JARVIS_NODE_NAME=satira on namangan: only namangan restarted and it was reported as satira (1064f390)."""
    root = _fake_root(tmp_path, (
        "import os, time, pathlib\n"
        "log = pathlib.Path(__file__).resolve().parent.parent / 'var/logs/restart.log'\n"
        "log.open('a').write('scheduled safe restart on ' + os.environ['JARVIS_NODE_NAME'] + '\\n')\n"
        "time.sleep(20)\n"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text("#!/bin/sh\necho '{\"node\":\"standby\",\"active_holder\":\"holdernode\"}'\n")
    (bin_dir / "ssh").write_text(f"#!/bin/sh\necho \"$@\" > {tmp_path}/ssh_args\n")
    (bin_dir / "systemctl").write_text(
        "#!/bin/sh\n"
        "case \"$*\" in *is-active*jarvis.service*) echo inactive;; *) exec /usr/bin/systemctl \"$@\";; esac\n")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    unit = f"jarvis-wrapper-test-{uuid.uuid4().hex[:8]}.service"
    env = dict(os.environ, JARVIS_RESTART_UNIT=unit, PATH=f"{bin_dir}:{os.environ['PATH']}", JARVIS_NODE_NAME="holdernode")
    env.pop("JARVIS_NO_FORWARD", None)
    try:
        r = subprocess.run(["sh", str(root / "scripts" / SCRIPT.name), "manual", "0"],
                           cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        assert "this machine is standby, not holdernode" in r.stderr
        assert "scheduled safe restart on standby" in (root / "var/logs/restart.log").read_text()
        assert "JARVIS_NODE_NAME=holdernode" in (tmp_path / "ssh_args").read_text()
    finally:
        _stop(unit)
