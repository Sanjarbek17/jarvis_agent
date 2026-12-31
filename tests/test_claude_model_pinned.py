"""Ticket 00b07e81: node workers must run on the requested model, and a wrong model must be reported."""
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
