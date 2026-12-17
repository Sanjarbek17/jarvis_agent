"""Safe restart on Namangan (ticket 1497f678): node_agent graceful shutdown and restart_namangan timeouts."""
import asyncio
import json
import socket
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
import uvicorn

from scripts import node_agent, restart_namangan


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_node_agent_passes_graceful_shutdown_timeout(monkeypatch):
    assert 0 < node_agent.GRACEFUL_SHUTDOWN_TIMEOUT <= 10
    seen = {}

    def fake_run(app, **kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(node_agent.accounts, "apply_claude_token", lambda: None)
    monkeypatch.setattr(node_agent, "build_app", lambda: "APP")
    monkeypatch.setattr(node_agent.uvicorn, "run", fake_run)
    monkeypatch.setattr(node_agent.sys, "argv", ["node_agent.py"])

    node_agent.main()
    assert seen["timeout_graceful_shutdown"] == node_agent.GRACEFUL_SHUTDOWN_TIMEOUT


def test_node_agent_shuts_down_promptly_while_mac_poll_is_open(monkeypatch):
    monkeypatch.setattr(node_agent.cluster, "verify_bearer", lambda _h: True)
    port = _free_port()

    async def go():
        app = node_agent.build_app(node_agent.ClusterOps(node_name="namangan", is_jarvis_running=lambda: True))
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=port,
                log_level="warning",
                lifespan="off",
                timeout_graceful_shutdown=1,
            )
        )
        srv = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.02)

        async def open_poll():
            async with httpx.AsyncClient() as client:
                with pytest.raises(Exception):
                    await client.get(f"http://127.0.0.1:{port}/mac/poll?wait=30", timeout=10)

        poll_task = asyncio.create_task(open_poll())
        await asyncio.sleep(0.1)

        t0 = time.monotonic()
        server.should_exit = True
        await asyncio.wait_for(srv, timeout=4.0)
        elapsed = time.monotonic() - t0
        poll_task.cancel()
        await asyncio.gather(poll_task, return_exceptions=True)
        assert elapsed < 3.0

    asyncio.run(go())


def test_restart_namangan_timeout_exceeds_systemd_stop_limit():
    assert restart_namangan.SYSTEMCTL_RESTART_TIMEOUT >= 120


def _patch_restart_paths(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(restart_namangan, "HERE", tmp_path)
    monkeypatch.setattr(restart_namangan, "LOG", tmp_path / "var" / "logs" / "restart.log")
    monkeypatch.setattr(restart_namangan, "FLAG", tmp_path / "var" / "restart_pending")
    monkeypatch.setattr(restart_namangan, "WORKERS", tmp_path / "var" / "state" / "workers.json")
    monkeypatch.setattr(restart_namangan, "ANSWERING", tmp_path / "var" / "state" / "answering")
    monkeypatch.setattr(restart_namangan, "CGROUP_PROCS", tmp_path / "cgroup.procs")


def test_restart_namangan_runs_both_units_with_full_timeout(tmp_path, monkeypatch):
    _patch_restart_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(restart_namangan, "jarvis_main_pid", lambda: 0)
    monkeypatch.setattr(restart_namangan, "busy_reason", lambda _jpid, calls=True: "")
    monkeypatch.setattr(restart_namangan, "wait_http", lambda _url, _timeout=20.0: True)

    calls = []

    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["systemctl", "--user", "is-active"]:
            return MagicMock(returncode=0, stdout="active\n", stderr="")
        calls.append((cmd, kwargs.get("timeout")))
        return MagicMock(returncode=0, stdout="abc123\n", stderr="")

    monkeypatch.setattr(restart_namangan.subprocess, "run", fake_run)

    rc = restart_namangan.main([], self_exit_grace=0)
    assert rc == 0
    assert not (tmp_path / "var" / "restart_pending").exists()
    assert calls[0] == (["systemctl", "--user", "restart", "jarvis-node.service"], restart_namangan.SYSTEMCTL_RESTART_TIMEOUT)
    assert calls[1] == (["systemctl", "--user", "restart", "jarvis.service"], restart_namangan.SYSTEMCTL_RESTART_TIMEOUT)


def test_restart_namangan_leaves_a_standby_jarvis_stopped(tmp_path, monkeypatch):
    """On a standby (another node holds Jarvis) jarvis.service is down on purpose: starting it would run two Jarvises."""
    _patch_restart_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(restart_namangan, "jarvis_main_pid", lambda: 0)
    monkeypatch.setattr(restart_namangan, "busy_reason", lambda _jpid, calls=True: "")
    monkeypatch.setattr(restart_namangan, "wait_http", lambda _url, _timeout=20.0: True)
    restarted = []

    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["systemctl", "--user", "is-active"]:
            return MagicMock(returncode=3, stdout="inactive\n", stderr="")
        if cmd[:3] == ["systemctl", "--user", "restart"]:
            restarted.append(cmd[3])
        return MagicMock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(restart_namangan.subprocess, "run", fake_run)
    assert restart_namangan.main([], self_exit_grace=0) == 0
    assert restarted == ["jarvis-node.service"]
    assert "standby" in (tmp_path / "var" / "logs" / "restart.log").read_text()


@pytest.mark.parametrize("node_exc", [
    subprocess.TimeoutExpired(["systemctl", "--user", "restart", "jarvis-node.service"], 120),
    subprocess.CalledProcessError(1, ["systemctl", "--user", "restart", "jarvis-node.service"], stderr="unit failed"),
])
def test_restart_namangan_still_restarts_jarvis_when_node_restart_fails(tmp_path, monkeypatch, node_exc):
    _patch_restart_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(restart_namangan, "jarvis_main_pid", lambda: 0)
    monkeypatch.setattr(restart_namangan, "busy_reason", lambda _jpid, calls=True: "")
    monkeypatch.setattr(restart_namangan, "wait_http", lambda _url, _timeout=20.0: True)

    seen_units = []

    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["systemctl", "--user", "is-active"]:
            return MagicMock(returncode=0, stdout="active\n", stderr="")
        if cmd[:3] == ["systemctl", "--user", "restart"]:
            seen_units.append(cmd[3])
            if cmd[3] == "jarvis-node.service":
                raise node_exc
        return MagicMock(returncode=0, stdout="abc123\n", stderr="")

    monkeypatch.setattr(restart_namangan.subprocess, "run", fake_run)

    rc = restart_namangan.main([], self_exit_grace=0)
    assert rc == 1
    assert seen_units == ["jarvis-node.service", "jarvis.service"]
    assert not (tmp_path / "var" / "restart_pending").exists()
    log_text = (tmp_path / "var" / "logs" / "restart.log").read_text()
    assert "ERROR: systemctl --user restart jarvis-node.service" in log_text
    assert "jarvis.service restart finished (cmd_ok=True" in log_text


def test_restart_namangan_busy_reason_checks(tmp_path, monkeypatch):
    _patch_restart_paths(monkeypatch, tmp_path)
    (tmp_path / "var" / "state" / "answering").mkdir(parents=True)
    workers = tmp_path / "var" / "state" / "workers.json"
    workers.write_text(json.dumps({"w1": {"host": "namangan", "pid": 99999}}))
    monkeypatch.setattr(restart_namangan, "pid_alive", lambda pid: pid == 99999)
    monkeypatch.setattr(restart_namangan, "NODE_NAME", "namangan")

    assert "local worker w1" in restart_namangan.busy_reason(0)

    workers.write_text("{}")
    ans = tmp_path / "var" / "state" / "answering" / "chat-1"
    ans.write_text("1")
    assert "chat answer active" in restart_namangan.busy_reason(0)

    ans.unlink()
    assert restart_namangan.busy_reason(0) == ""
