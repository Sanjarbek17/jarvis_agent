"""Workers must not live in jarvis-node.service's cgroup (ticket fe98fc59)."""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core import workerscope


def test_scoped_cmd_wraps_in_scope(monkeypatch):
    monkeypatch.setattr(workerscope.shutil, "which", lambda n: "/usr/bin/systemd-run")
    monkeypatch.setattr(workerscope.Path, "exists", lambda self: True)
    cmd, env = workerscope.scoped_cmd(["claude", "-p", "x"], "ab/c d")
    assert cmd[:4] == ["/usr/bin/systemd-run", "--user", "--scope", "--quiet"]
    assert cmd[-3:] == ["claude", "-p", "x"] and "--unit=jarvis-worker-ab-c-d-" in " ".join(cmd)
    assert "XDG_RUNTIME_DIR" in env


def test_scoped_cmd_plain_without_systemd(monkeypatch):
    monkeypatch.setattr(workerscope.shutil, "which", lambda n: None)
    assert workerscope.scoped_cmd(["a"], "r") == (["a"], {})


# --- processes a finished worker leaves behind end with its scope (ticket a959d976) ---------------------------

@pytest.fixture
def real_systemd(monkeypatch):
    monkeypatch.setattr(workerscope, "shutil", shutil)      # conftest hides systemd from every test; these need it
    _need_systemd()


def _need_systemd():
    if not shutil.which("systemd-run") or not Path(f"/run/user/{os.getuid()}/systemd").exists():
        pytest.skip("no systemd user session")


def _start_worker_with_leftover(ref: str):
    """A 'worker' that starts a background child and then exits: the child (like a test Chrome) stays in the scope."""
    ref = f"{ref}-{os.getpid()}"       # two test runs on one machine must not share the pid file or the scope name (ticket a7d01ee8)
    cmd, env = workerscope.scoped_cmd(["sh", "-c", "sleep 300 & echo $! > \"$0\"; exit 0", str(Path(f"/tmp/{ref}.pid"))], ref)
    p = subprocess.Popen(cmd, env={**os.environ, **env}, start_new_session=True)
    p.wait(timeout=20)
    for _ in range(50):
        if Path(f"/tmp/{ref}.pid").exists() and Path(f"/tmp/{ref}.pid").read_text().strip():
            break
        time.sleep(0.1)
    child = int(Path(f"/tmp/{ref}.pid").read_text())
    Path(f"/tmp/{ref}.pid").unlink()
    return workerscope.unit_of(cmd), child, p.pid


def _alive(pid: int) -> bool:
    try:
        return "sleep" in Path(f"/proc/{pid}/comm").read_text()
    except OSError:
        return False


def test_leftover_of_finished_worker_ends_with_scope(real_systemd):
    unit, child, wpid = _start_worker_with_leftover("t-leftover")
    try:
        assert unit and _alive(child)                 # the scope outlives the worker: this was the bug
        assert workerscope.stop_if_ended({"pid": wpid, "scope": unit, "born": ""})
        for _ in range(50):
            if not _alive(child):
                break
            time.sleep(0.1)
        assert not _alive(child)
    finally:
        workerscope.stop(unit)


def test_stop_if_ended_keeps_a_running_worker(real_systemd):
    assert not workerscope.stop_if_ended({"pid": os.getpid(), "scope": "jarvis-worker-x-1.scope"})


def test_stop_refuses_other_units():
    assert not workerscope.stop("jarvis.service") and not workerscope.stop("")


def test_sweep_stops_ownerless_scopes_only(tmp_path, monkeypatch, real_systemd):
    unit, child, wpid = _start_worker_with_leftover("t-sweep")
    monkeypatch.setattr(workerscope, "_active_units", lambda: [unit])     # never touch other real scopes
    try:
        assert workerscope.sweep(tmp_path) == []                     # too young: its worker may not be listed yet
        assert workerscope.sweep(tmp_path, min_age=0) == [unit]        # no entry owns it
        for _ in range(50):
            if not _alive(child):
                break
            time.sleep(0.1)
        assert not _alive(child)
    finally:
        workerscope.stop(unit)
