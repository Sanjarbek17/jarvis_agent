"""Ticket 00b07e81: node workers must run on the requested model, and a wrong model must be reported."""
import hashlib
import json
import subprocess
from pathlib import Path

from core import claudecli, runner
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


def test_runner_payload_carries_the_brain_model():
    import inspect
    src = inspect.getsource(runner)
    assert '"claude_model": BRAIN_MODEL' in src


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


def test_runner_calls_the_init_check():
    import inspect
    assert "claudecli.init_warning(BRAIN_MODEL, event, host)" in inspect.getsource(runner)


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
