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
    monkeypatch.setattr(restart_namangan, "TICKETS", tmp_path / "var" / "state" / "restart_tickets.json")
    monkeypatch.setattr(restart_namangan, "WORKERS", tmp_path / "var" / "state" / "workers.json")
    monkeypatch.setattr(restart_namangan, "REMOTE_WORKERS", tmp_path / "var" / "state" / "remote_workers.json")
    monkeypatch.setattr(restart_namangan, "ANSWERING", tmp_path / "var" / "state" / "answering")
    monkeypatch.setattr(restart_namangan, "CGROUP_PROCS", tmp_path / "cgroup.procs")
    monkeypatch.setattr(restart_namangan, "NODE_CGROUP_PROCS", tmp_path / "node_cgroup.procs")
    monkeypatch.setattr(
        restart_namangan,
        "resolve_cgroup_procs",
        lambda unit="jarvis.service": (tmp_path / "node_cgroup.procs") if unit == "jarvis-node.service" else (tmp_path / "cgroup.procs"),
    )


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
    monkeypatch.setattr(restart_namangan, "update_code", lambda: (True, "code update: stubbed"))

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
    monkeypatch.setattr(restart_namangan, "update_code", lambda: (True, "code update: stubbed"))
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
    monkeypatch.setattr(restart_namangan, "update_code", lambda: (True, "code update: stubbed"))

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

    assert restart_namangan.busy_reason(0) == ""   # a scoped worker survives the restart: not waited for

    workers.write_text("{}")
    ans = tmp_path / "var" / "state" / "answering" / "chat-1"
    ans.write_text("1")
    assert "chat answer active" in restart_namangan.busy_reason(0)

    ans.unlink()
    assert restart_namangan.busy_reason(0) == ""


def test_restart_namangan_busy_reason_checks_remote_workers_and_node_cgroup(tmp_path, monkeypatch):
    _patch_restart_paths(monkeypatch, tmp_path)
    (tmp_path / "var" / "state").mkdir(parents=True)
    remote = tmp_path / "var" / "state" / "remote_workers.json"
    remote.write_text(json.dumps({
        "stale1": {"pid": 11111, "host": "namangan"},
        "540bfe44": {"pid": 22222, "host": "namangan"},
    }))
    monkeypatch.setattr(restart_namangan, "pid_alive", lambda pid: pid in (22222, 33333, 44444))
    assert restart_namangan.busy_reason(0) == ""   # remote workers run in their own scope: not waited for

    # Dead remote worker entry is ignored, and jarvis-node.service cgroup active workers still block
    remote.write_text(json.dumps({"stale1": {"pid": 11111, "host": "namangan"}}))
    node_cg = tmp_path / "node_cgroup.procs"
    node_cg.write_text("44444\n33333\n")
    monkeypatch.setattr(
        restart_namangan,
        "cmdline",
        lambda pid: {
            44444: "bash -c echo /agy -p fake",
            33333: "/home/namangan/.local/bin/agy -p Ticket 540bfe44",
        }.get(pid, ""),
    )
    reason = restart_namangan.busy_reason(0)
    assert "33333" in reason and "jarvis-node.service" in reason

    node_cg.write_text("44444\n")
    assert restart_namangan.busy_reason(0) == ""


def test_resolve_cgroup_procs_uses_unit_specific_fallback(monkeypatch):
    monkeypatch.setattr(
        restart_namangan.subprocess,
        "run",
        lambda *a, **kw: MagicMock(returncode=1, stdout=""),
    )
    assert restart_namangan.resolve_cgroup_procs("jarvis.service") == restart_namangan.CGROUP_PROCS
    assert restart_namangan.resolve_cgroup_procs("jarvis-node.service") == restart_namangan.NODE_CGROUP_PROCS


def test_resolve_worker_pid_prefers_state_or_ancestor_over_subshell(tmp_path, monkeypatch):
    _patch_restart_paths(monkeypatch, tmp_path)
    (tmp_path / "var" / "state").mkdir(parents=True)
    remote = tmp_path / "var" / "state" / "remote_workers.json"
    remote.write_text(json.dumps({"edb39945": {"pid": 7001, "host": "namangan"}}))
    monkeypatch.setattr(restart_namangan, "pid_alive", lambda pid: pid in (7001, 7002, 8001, 8002))

    # Tracked remote worker PID wins over passed subshell PID or omitted PID
    assert restart_namangan.resolve_worker_pid("edb39945", 7002) == 7001
    assert restart_namangan.resolve_worker_pid("edb39945", 0) == 7001

    # Untracked subshell PID walks up parent_pid to enclosing agy/claude -p worker
    monkeypatch.setattr(
        restart_namangan,
        "cmdline",
        lambda pid: {
            8002: "bash -c scripts/safe_restart_namangan.sh other $$",
            8001: "/home/namangan/.local/bin/claude -p Ticket other",
        }.get(pid, ""),
    )
    monkeypatch.setattr(restart_namangan, "parent_pid", lambda pid: {8002: 8001, 8001: 1}.get(pid, 0))
    assert restart_namangan.resolve_worker_pid("other", 8002) == 8001


def test_restart_namangan_waits_for_actual_remote_worker_pid_and_cleanup(tmp_path, monkeypatch):
    _patch_restart_paths(monkeypatch, tmp_path)
    (tmp_path / "var" / "state").mkdir(parents=True)
    remote = tmp_path / "var" / "state" / "remote_workers.json"
    remote.write_text(json.dumps({"edb39945": {"pid": 9001, "host": "namangan"}}))

    # Subshell PID 9002 is already dead, while real worker 9001 stays alive for 2 polls then exits,
    # and cleanup removes remote_workers.json entry on poll 4.
    polls = {"n": 0}

    def fake_alive(pid: int) -> bool:
        if pid == 9002:
            return False
        if pid == 9001:
            polls["n"] += 1
            if polls["n"] == 3:
                remote.write_text("{}")
            return polls["n"] < 3
        return False

    monkeypatch.setattr(restart_namangan, "pid_alive", fake_alive)
    monkeypatch.setattr(restart_namangan, "jarvis_main_pid", lambda: 0)
    monkeypatch.setattr(restart_namangan, "wait_http", lambda _url, _timeout=20.0: True)
    monkeypatch.setattr(restart_namangan, "update_code", lambda: (True, "code update: stubbed"))
    monkeypatch.setattr(
        restart_namangan.subprocess,
        "run",
        lambda cmd, **kwargs: MagicMock(returncode=3 if "is-active" in cmd else 0, stdout="inactive\n" if "is-active" in cmd else "", stderr=""),
    )

    rc = restart_namangan.main(["edb39945", "9002"], self_exit_grace=0, poll_interval=0.01)
    assert rc == 0
    assert polls["n"] >= 3
    log_text = (tmp_path / "var" / "logs" / "restart.log").read_text()
    assert "pid 9001, resolved from 9002" in log_text


def test_restart_namangan_post_exit_cleanup_timeout_does_not_hang(tmp_path, monkeypatch):
    _patch_restart_paths(monkeypatch, tmp_path)
    (tmp_path / "var" / "state").mkdir(parents=True)
    remote = tmp_path / "var" / "state" / "remote_workers.json"
    remote.write_text(json.dumps({"edb39945": {"pid": 9101, "host": "namangan"}}))

    monkeypatch.setattr(restart_namangan, "pid_alive", lambda _pid: False)
    monkeypatch.setattr(restart_namangan, "jarvis_main_pid", lambda: 0)
    monkeypatch.setattr(restart_namangan, "wait_http", lambda _url, _timeout=20.0: True)
    monkeypatch.setattr(restart_namangan, "update_code", lambda: (True, "code update: stubbed"))
    monkeypatch.setattr(
        restart_namangan.subprocess,
        "run",
        lambda cmd, **kwargs: MagicMock(returncode=3 if "is-active" in cmd else 0, stdout="inactive\n" if "is-active" in cmd else "", stderr=""),
    )

    rc = restart_namangan.main(
        ["edb39945", "9101"],
        self_exit_grace=0,
        post_exit_cleanup_timeout=0.05,
        poll_interval=0.01,
    )
    assert rc == 0
    log_text = (tmp_path / "var" / "logs" / "restart.log").read_text()
    assert "state entry still present after" in log_text


def test_an_idle_chat_brain_is_not_a_worker():
    """A brain is `claude -p` too and lives for hours: the restart waited for it (live on satira)."""
    brain = "claude -p --input-format stream-json --output-format stream-json --model m"
    assert not restart_namangan.is_worker_cmdline(brain)
    assert not restart_namangan.is_worker_cmdline("agy -p --input-format stream-json --output-format stream-json")
    assert restart_namangan.is_worker_cmdline("claude -p do-the-ticket --model m --output-format stream-json")


def _git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True).stdout.strip()


def _repo_pair(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "dev", str(origin)], check=True)
    node, other = tmp_path / "node", tmp_path / "other"
    for d in (node, other):
        subprocess.run(["git", "clone", "-q", str(origin), str(d)], check=True, capture_output=True)
        _git(d, "config", "user.email", "t@t"); _git(d, "config", "user.name", "t")
        _git(d, "checkout", "-q", "-B", "dev")
    (node / "a").write_text("1"); _git(node, "add", "a"); _git(node, "commit", "-qm", "one"); _git(node, "push", "-q", "origin", "dev")
    _git(other, "pull", "-q", "origin", "dev")
    (other / "a").write_text("2"); _git(other, "commit", "-qam", "two"); _git(other, "push", "-q", "origin", "dev")
    return node, other


def test_update_code_fast_forwards_to_origin_dev(tmp_path, monkeypatch):
    from core import gitsync
    node, other = _repo_pair(tmp_path)
    monkeypatch.setattr(restart_namangan, "HERE", node)
    monkeypatch.setattr(gitsync, "github_remote_url", lambda repo: "file://x")
    ok, note = restart_namangan.update_code()
    assert ok, note
    assert _git(node, "rev-parse", "--short", "HEAD") == _git(other, "rev-parse", "--short", "HEAD")
    assert "pulled" in note


def test_update_code_reports_when_it_cannot_update(tmp_path, monkeypatch):
    from core import gitsync
    node, other = _repo_pair(tmp_path)
    (node / "a").write_text("dirty")      # a tracked change blocks the fast-forward
    old = _git(node, "rev-parse", "--short", "HEAD")
    monkeypatch.setattr(restart_namangan, "HERE", node)
    monkeypatch.setattr(gitsync, "github_remote_url", lambda repo: "file://x")
    ok, note = restart_namangan.update_code()
    assert not ok
    assert "NOT updated" in note and "dirty_skipped" in note and old in note


def test_update_code_never_forces_untracked_conflict_or_branch(tmp_path, monkeypatch):
    from core import gitsync
    node, other = _repo_pair(tmp_path)
    (other / "AGENTS.md").write_text("tracked on dev\n")
    _git(other, "add", "AGENTS.md")
    _git(other, "commit", "-qm", "add AGENTS.md")
    _git(other, "push", "-q", "origin", "dev")

    (node / "AGENTS.md").write_text("old untracked\n")
    old = _git(node, "rev-parse", "--short", "HEAD")
    monkeypatch.setattr(restart_namangan, "HERE", node)
    monkeypatch.setattr(gitsync, "github_remote_url", lambda repo: "file://x")
    ok, note = restart_namangan.update_code()
    assert not ok
    assert "pull_failed" in note and old in note
    assert _git(node, "rev-parse", "--short", "HEAD") == old
    assert (node / "AGENTS.md").read_text() == "old untracked\n"

    _git(node, "checkout", "-qb", "ticket-work")
    ok2, note2 = restart_namangan.update_code()
    assert not ok2
    assert "not_on_dev" in note2
    assert _git(node, "branch", "--show-current") == "ticket-work"


def test_forwarded_restart_ends_on_origin_dev_head(tmp_path, monkeypatch):
    from core import gitsync, restartwait
    satira, other = _repo_pair(tmp_path)
    expected_head = _git(other, "rev-parse", "--short", "HEAD")
    _patch_restart_paths(monkeypatch, satira)
    monkeypatch.setattr(restart_namangan, "NODE_NAME", "satira")
    monkeypatch.setattr(restart_namangan, "jarvis_main_pid", lambda: 0)
    monkeypatch.setattr(restart_namangan, "busy_reason", lambda _jpid, calls=True: "")
    monkeypatch.setattr(restart_namangan, "wait_http", lambda _url, _timeout=20.0: True)
    monkeypatch.setattr(gitsync, "github_remote_url", lambda repo: "file://x")
    monkeypatch.setenv("JARVIS_RESTART_TICKET", "66278e59")

    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["systemctl", "--user", "is-active"]:
            return MagicMock(returncode=0, stdout="active\n", stderr="")
        if cmd[:3] == ["systemctl", "--user", "restart"]:
            # Fast-forward already happened before services restart
            assert _git(satira, "rev-parse", "--short", "HEAD") == expected_head
            return MagicMock(returncode=0, stdout="", stderr="")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(restart_namangan.subprocess, "run", fake_run)

    rc = restart_namangan.main(["forwarded", "0"], self_exit_grace=0)
    assert rc == 0
    assert _git(satira, "rev-parse", "--short", "HEAD") == expected_head
    log_text = (satira / "var" / "logs" / "restart.log").read_text()
    assert f"code update: pulled, head={expected_head}" in log_text
    assert f"jarvis.service restart finished (cmd_ok=True, new_pid=0, health_ok=True, head={expected_head})" in log_text
    tickets = satira / "var" / "state" / "restart_tickets.json"
    assert restartwait.state(tickets, "66278e59") == "done"
    assert restartwait.detail(tickets, "66278e59") == ""


def test_forwarded_restart_that_cannot_update_reports_log_and_ticket(tmp_path, monkeypatch):
    from core import cluster, gitsync, restartwait
    satira, other = _repo_pair(tmp_path)
    old_head = _git(satira, "rev-parse", "--short", "HEAD")
    (satira / "a").write_text("dirty")      # blocks fast-forward
    _patch_restart_paths(monkeypatch, satira)
    monkeypatch.setattr(restart_namangan, "NODE_NAME", "satira")
    monkeypatch.setattr(restart_namangan, "jarvis_main_pid", lambda: 0)
    monkeypatch.setattr(restart_namangan, "busy_reason", lambda _jpid, calls=True: "")
    monkeypatch.setattr(restart_namangan, "wait_http", lambda _url, _timeout=20.0: True)
    monkeypatch.setattr(gitsync, "github_remote_url", lambda repo: "file://x")
    monkeypatch.setenv("JARVIS_RESTART_TICKET", "66278e59")

    # Fake scripts/board.py so we verify the ticket log call in total isolation
    (satira / "scripts").mkdir(parents=True, exist_ok=True)
    logged = satira / "board_logged.txt"
    (satira / "scripts" / "board.py").write_text(
        "import sys\n"
        f"open({str(logged)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
    )

    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["systemctl", "--user", "is-active"]:
            return MagicMock(returncode=0, stdout="active\n", stderr="")
        if cmd[:3] == ["systemctl", "--user", "restart"]:
            return MagicMock(returncode=0, stdout="", stderr="")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(restart_namangan.subprocess, "run", fake_run)

    rc = restart_namangan.main(["forwarded", "0"], self_exit_grace=0)
    assert rc == 0
    assert _git(satira, "rev-parse", "--short", "HEAD") == old_head
    log_text = (satira / "var" / "logs" / "restart.log").read_text()
    assert f"WARNING: code NOT updated (dirty_skipped), restarting on old code head={old_head}" in log_text
    reason = (satira / "var" / "restart_reason").read_text()
    assert f"satira stayed on old code (dirty_skipped, head={old_head})" in reason
    assert "stayed on old code" not in cluster.restart_sentence(reason)   # internal wording is never quoted
    tickets = satira / "var" / "state" / "restart_tickets.json"
    assert restartwait.state(tickets, "66278e59") == "done"
    assert "satira stayed on old code" in restartwait.detail(tickets, "66278e59")
    assert f"log 66278e59 satira stayed on old code (dirty_skipped, head={old_head})" in logged.read_text()
