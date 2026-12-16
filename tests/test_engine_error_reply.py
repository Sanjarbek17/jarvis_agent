"""Ticket e282742a: after switching to Gemini the app chat got "(stopped)" then "(no reply)" because the
agy login on the node was gone; the brain swallowed the engine error and kept the stop flag of its own
engine-change restart. It must say what failed instead, and get_status must name the engine in use."""
import asyncio
import json
import time
from unittest.mock import AsyncMock

from core import accounts, brain as brain_mod


class _Stdin:
    def write(self, data):
        pass

    async def drain(self):
        pass

    def close(self):
        pass


class _Stdout:
    def __init__(self, lines):
        self._lines = [json.dumps(x).encode() + b"\n" for x in lines]

    async def readline(self):
        return self._lines.pop(0) if self._lines else b""


class _Proc:
    def __init__(self, lines):
        self.pid = 4242
        self.returncode = None
        self.stdin = _Stdin()
        self.stdout = _Stdout(lines)

    def terminate(self):
        self.returncode = 0

    async def wait(self):
        self.returncode = 0
        return 0


def _set_engine(pref: str):
    st = accounts.load_store()
    st["preferred_engine"] = pref
    accounts.save_store(st)
    accounts._bump_generation()


def test_engine_switch_then_agy_auth_error_is_reported_not_stopped(monkeypatch):
    monkeypatch.setattr(brain_mod, "JARVIS_ENGINE", "claude")
    monkeypatch.setattr(accounts, "JARVIS_ENGINE", "claude")
    monkeypatch.setattr(brain_mod, "ensure_agy_mcp", lambda *a, **k: True)
    monkeypatch.setattr(brain_mod.memory, "context_for", AsyncMock(return_value=""))
    monkeypatch.setattr(brain_mod.memory, "log_exchange", AsyncMock())

    started = []

    async def fake_exec(*cmd, **kw):
        started.append(cmd[0])
        if cmd[0] == "claude":
            return _Proc([
                {"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "Switched."}}, "session_id": "c1"},
                {"type": "result", "result": "Switched.", "is_error": False, "session_id": "c1"},
            ])
        return _Proc([{"event": "result", "result": {
            "conversation_id": "", "status": "ERROR", "response": "",
            "error": "authentication failed or timed out"}}])

    monkeypatch.setattr(brain_mod.asyncio, "create_subprocess_exec", fake_exec)

    b = brain_mod.Brain("chat")
    assert asyncio.run(b.reply("So switch to gemini then")) == "Switched."
    _set_engine("antigravity")          # what switch_engine did mid-conversation

    reply = asyncio.run(b.reply("Ok"))
    assert started == ["claude", brain_mod.AGY_CLI]
    assert b.was_stopped is False       # the engine-change restart is not a user stop
    assert "authentication failed or timed out" in reply
    assert "Antigravity" in reply and "/claude" in reply


def test_guest_brain_never_shows_engine_errors(monkeypatch):
    monkeypatch.setattr(brain_mod.memory, "context_for", AsyncMock(return_value=""))
    monkeypatch.setattr(brain_mod.memory, "log_exchange", AsyncMock())

    async def fake_exec(*cmd, **kw):
        return _Proc([{"type": "result", "result": "Internal error xyz", "is_error": True, "session_id": "g"}])

    monkeypatch.setattr(brain_mod.asyncio, "create_subprocess_exec", fake_exec)
    b = brain_mod.Brain("guest")
    assert asyncio.run(b.reply("hi")) == ""


def _seed(emails):
    now = time.time()
    st = accounts.load_store()
    st["active_email"] = emails[0]
    st["accounts"] = {e: {"email": e, "payload": {"id_token_email": e, "token": {"access_token": "x"}},
                          "limited_until": 0.0, "updated_at": now} for e in emails}
    accounts.save_store(st)


def test_status_text_names_the_engine_in_use(monkeypatch):
    monkeypatch.setattr(accounts, "JARVIS_ENGINE", "claude")
    _seed(["a@gmail.com", "b@gmail.com"])
    _set_engine("antigravity")
    assert accounts.status_text().startswith("Engine: Antigravity (manual; account a@gmail.com")
    _set_engine("claude")
    assert accounts.status_text().startswith("Engine: Claude (manual;")
    _set_engine("")
    assert accounts.status_text().startswith("Engine: Claude (auto;")   # not "Antigravity account: ..."
    monkeypatch.setattr(accounts, "JARVIS_ENGINE", "antigravity")
    assert accounts.status_text().startswith("Engine: Antigravity (auto;")
