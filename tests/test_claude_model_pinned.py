"""Ticket 00b07e81: node workers must run on the requested model, and a wrong model must be reported."""
import asyncio
import hashlib
import json
import subprocess
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from starlette.testclient import TestClient

from core import board, claudecli, origin, remote, runner
from core.board import Ticket
import scripts.node_agent as node_agent


def _start(tmp_path, monkeypatch, payload):
    monkeypatch.setattr(node_agent, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(node_agent, "SHOTS", tmp_path / "shots")
    monkeypatch.setattr(node_agent, "REMOTE_WORKERS", tmp_path / "rw.json")
    monkeypatch.setattr(node_agent.accounts, "claude_cli", lambda: "/bin/claude")
    seen = {}

    class FakePopen:
        def __init__(self, cmd, **kw):
            seen["cmd"] = cmd
            self.pid = 5
    monkeypatch.setattr(node_agent.subprocess, "Popen", FakePopen)
    res = node_agent.worker_start({"project": "P", "ref": "r1", "cwd": str(tmp_path), "engine": "claude",
                                   "prompt": "hi", **payload})
    assert res["ok"]
    return seen["cmd"]


def test_node_worker_gets_the_model_the_runner_asked_for(tmp_path, monkeypatch):
    cmd = _start(tmp_path, monkeypatch, {"claude_model": "claude-opus-5-6"})
    assert cmd[cmd.index("--model") + 1] == "claude-opus-5-6"
    assert "Bash(sudo:*)" in cmd


def _run_ticket_on_a_node(tmp_path, monkeypatch, model):
    """Run a ticket on a faked node whose CLI reports `model`: (start payload, steps put on the board)."""
    for name in ("logs", "shots"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(runner, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(runner, "SHOTS", tmp_path / "shots")
    monkeypatch.setattr(runner, "SESSIONS", tmp_path / "sessions.json")
    monkeypatch.setattr(runner, "NODE_NAME", "satira")
    monkeypatch.setattr(runner, "IS_MAC", False)
    monkeypatch.setattr(runner, "project_host", lambda p: "namangan")
    monkeypatch.setattr(board, "project_host", lambda p: "namangan")
    monkeypatch.setattr(runner, "PROJECTS", {"Demo": {"folders": ["side_project/demo"], "host": "namangan"}})
    monkeypatch.setattr(runner.accounts, "active_engine", lambda *a, **k: "claude")
    monkeypatch.setattr(origin, "get", lambda ref: {"chat": ""})
    monkeypatch.setattr(runner, "_save_session", lambda k, v: None)
    monkeypatch.setattr(board, "update", AsyncMock())
    monkeypatch.setattr(board, "append_log", AsyncMock())
    monkeypatch.setattr(board, "body_lines", AsyncMock(return_value=[]))   # never the real Notion
    monkeypatch.setattr(runner.gitsync, "auto_ensure_project", AsyncMock())
    monkeypatch.setattr(runner.gitsync, "auto_sync_project", AsyncMock())
    start = AsyncMock(return_value={"ok": True, "pid": 999, "offset": 0})
    monkeypatch.setattr(remote, "start_remote_worker", start)
    monkeypatch.setattr(remote, "sync_to_remote", AsyncMock(return_value=({}, [])))
    monkeypatch.setattr(remote, "prepare_remote_work",
                        AsyncMock(return_value={"ok": True, "dirs": ["/tmp/demo"], "worktrees": []}))
    monkeypatch.setattr(remote, "cleanup_remote_worker", AsyncMock(return_value={"ok": True, "kept": []}))
    monkeypatch.setattr(remote, "sync_from_remote", AsyncMock())
    monkeypatch.setattr(remote, "sync_hosted_dns", AsyncMock())
    chunk = "".join(json.dumps(e) + "\n" for e in (
        {"type": "system", "subtype": "init", "model": model, "claude_code_version": "2.1.336", "session_id": "s1"},
        {"type": "result", "result": "All done.", "is_error": False, "session_id": "s1"}))
    polls = iter([{"chunk": chunk, "alive": True}, {"chunk": "", "alive": False}, {"chunk": "", "alive": False}])
    monkeypatch.setattr(remote, "poll_remote_worker", AsyncMock(
        side_effect=lambda *a, **k: {"ok": True, "known": True, "next_offset": len(chunk), "shots": [], **next(polls)}))
    steps = []

    async def push(card, pending):
        steps.extend(pending)

    async def go():
        r = runner.Runner(AsyncMock())
        monkeypatch.setattr(r, "_write", AsyncMock(return_value=True))
        monkeypatch.setattr(r, "_push_steps", push)
        await r._work(Ticket(page_id="p-r1", ref="r1", project="Demo", title="T", status="In progress",
                             jarvis="Queued", note="", sprint="", url=""))
        assert r.notify.call_args.args[1] == "done"
    asyncio.run(go())
    start.assert_awaited_once()
    payload = next(a for a in (*start.call_args.args, *start.call_args.kwargs.values())
                   if isinstance(a, dict) and "prompt" in a)
    return payload, steps


def test_node_ticket_asks_for_the_brain_model_and_reports_another_one(tmp_path, monkeypatch):
    payload, steps = _run_ticket_on_a_node(tmp_path, monkeypatch, "claude-other-1")
    assert payload["claude_model"] == runner.BRAIN_MODEL
    warned = [s for s in steps if "Wrong model" in s]
    assert len(warned) == 1 and "claude-other-1" in warned[0] and "namangan" in warned[0]


def test_node_ticket_on_the_right_model_has_no_warning(tmp_path, monkeypatch):
    _, steps = _run_ticket_on_a_node(tmp_path, monkeypatch, runner.BRAIN_MODEL)
    assert not [s for s in steps if "Wrong model" in s]


def test_mismatch_is_named_and_match_is_silent():
    assert claudecli.model_mismatch("claude-opus-5-6", "claude-opus-5-6") == ""
    assert claudecli.model_mismatch("claude-opus-5-6", "claude-opus-5-6[1m]") == ""
    msg = claudecli.model_mismatch("claude-opus-5-6", "claude-sonnet-5-5")
    assert "claude-opus-5-6" in msg and "claude-sonnet-5-5" in msg


def test_init_line_with_wrong_model_gives_a_warning():
    ev = {"type": "system", "subtype": "init", "model": "claude-sonnet-5-5", "claude_code_version": "2.1.336"}
    w = claudecli.init_warning("claude-opus-5-6", ev, "namangan")
    assert "Wrong model" in w and "claude-sonnet-5-5" in w and "namangan" in w
    assert claudecli.init_warning("claude-opus-5-6", {**ev, "model": "claude-opus-5-6"}, "namangan") == ""


def test_second_update_while_one_runs_does_not_stack(monkeypatch):
    claudecli._lock.acquire()
    try:
        monkeypatch.setattr(claudecli, "version", lambda: "2.1.1")
        res = claudecli.update(force=True)
        assert res["ran"] is False and res["running"] is True
    finally:
        claudecli._lock.release()


def _slow_node(tmp_path, monkeypatch, body=b"new binary", checksum=None):
    """A node on 2.1.1 whose `claude update` fails and whose curl delivers 4 bytes per call, resuming."""
    versions = tmp_path / "versions"
    versions.mkdir()
    (versions / "2.1.1").write_bytes(b"old")
    (versions / "2.1.2").write_bytes(b"")          # the placeholder a failed `claude update` leaves
    link = tmp_path / "claude"
    link.symlink_to(versions / "2.1.1")
    monkeypatch.setattr(claudecli, "VERSIONS", versions)
    monkeypatch.setattr(claudecli, "LINK", link)
    monkeypatch.setattr(claudecli, "PARTS", tmp_path / "parts")
    monkeypatch.setattr(claudecli, "STAMP", tmp_path / "stamp")
    monkeypatch.setattr(claudecli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(claudecli.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(claudecli.accounts, "claude_cli", lambda: str(link))
    monkeypatch.setattr(claudecli, "version", lambda: link.readlink().name)
    monkeypatch.setattr(claudecli.time, "sleep", lambda s: None)
    manifest = {"platforms": {"linux-x64": {"size": len(body),
                                            "checksum": checksum or hashlib.sha256(body).hexdigest()}}}
    monkeypatch.setattr(claudecli, "_fetch", lambda url: "2.1.2\n" if url.endswith("latest") else json.dumps(manifest))
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[1] == "update":
            return subprocess.CompletedProcess(cmd, 1, stdout="Error: Download timed out: exceeded the total deadline")
        part = Path(cmd[cmd.index("-o") + 1])
        have = part.read_bytes() if part.exists() else b""
        part.write_bytes(have + body[len(have):len(have) + 4])
        return subprocess.CompletedProcess(cmd, 0 if len(have) + 4 >= len(body) else 28)
    monkeypatch.setattr(claudecli.subprocess, "run", run)
    return link, calls


def test_slow_node_finishes_the_update_by_resuming(tmp_path, monkeypatch):
    link, calls = _slow_node(tmp_path, monkeypatch)
    res = claudecli.update()
    assert (res["before"], res["after"]) == ("2.1.1", "2.1.2")
    assert link.read_bytes() == b"new binary"
    assert len(calls) == 4                         # the failed update, then three resumed pieces
    assert (tmp_path / "stamp").exists()


def test_bad_checksum_keeps_the_old_cli_and_is_retried(tmp_path, monkeypatch):
    link, _ = _slow_node(tmp_path, monkeypatch, checksum="0" * 64)
    res = claudecli.update()
    assert res["after"] == "2.1.1" and link.read_bytes() == b"old"
    assert "checksum" in res["output"]
    assert not (tmp_path / "stamp").exists()       # a failed update does not count as checked


def _curl_fails(monkeypatch, codes, stderr):
    """curl fails with these exit codes in turn, then works as in _slow_node; returns the curl calls."""
    real, left, curls = claudecli.subprocess.run, list(codes), []

    def run(cmd, **kw):
        if cmd[0] == "curl":
            curls.append(cmd)
            if left:
                return subprocess.CompletedProcess(cmd, left.pop(0), stdout="", stderr=stderr)
        return real(cmd, **kw)
    monkeypatch.setattr(claudecli.subprocess, "run", run)
    return curls


@pytest.mark.parametrize("code, stderr", [(22, "curl: (22) The requested URL returned error: 404"),
                                          (23, "curl: (23) Failure writing output to destination")])
def test_a_permanent_download_error_stops_at_once_and_is_named(tmp_path, monkeypatch, code, stderr):
    link, _ = _slow_node(tmp_path, monkeypatch)
    curls = _curl_fails(monkeypatch, [code], stderr)
    res = claudecli.update()
    assert len(curls) == 1 and res["after"] == "2.1.1"
    assert stderr in res["output"]
    assert not (tmp_path / "stamp").exists()


def test_network_errors_are_retried(tmp_path, monkeypatch):
    _slow_node(tmp_path, monkeypatch)
    curls = _curl_fails(monkeypatch, [6, 28, 56], "curl: network")
    assert claudecli.update()["after"] == "2.1.2"
    assert len(curls) == 6                         # three failures, then three resumed pieces


def test_update_endpoint_reads_the_version_off_the_loop_and_before_the_update(monkeypatch):
    order, updated = [], threading.Event()

    def version():
        with pytest.raises(RuntimeError):          # no event loop in this thread: the agent is not blocked
            asyncio.get_running_loop()
        order.append("version")
        return "2.1.1"

    def update(force=False):
        order.append(f"update force={force}")
        updated.set()
    monkeypatch.setattr(claudecli, "version", version)
    monkeypatch.setattr(claudecli, "update", update)
    monkeypatch.setattr(node_agent, "_auth_ok", lambda request: True)
    res = TestClient(node_agent.build_app()).post("/cluster/claude_update").json()
    assert updated.wait(5)
    assert res["started"] is True and res["before"] == "2.1.1"
    assert order == ["version", "update force=True"]
