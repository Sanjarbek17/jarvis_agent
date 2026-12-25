"""Ticket 62cc2aa6: the Antigravity brain had no Jarvis tools on satira, because agy only loads MCP
servers from its own user config and nobody had added Jarvis's tools server there. Jarvis now
registers it itself before an Antigravity brain starts."""
import asyncio
import subprocess
from types import SimpleNamespace as NS

from core import accounts, brain

URL = f"http://127.0.0.1:{brain.PORTS['chat']}/mcp?key={brain.TOOLS_KEY}"


def fake_agy(monkeypatch, listed: str):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd[1:])
        return NS(stdout=listed if cmd[1:3] == ["mcp", "list"] else "", returncode=0)

    monkeypatch.setattr(brain.subprocess, "run", run)
    monkeypatch.setattr(brain, "_agy_mcp_url", "")
    return calls


def test_registers_jarvis_when_agy_has_no_servers(monkeypatch):
    calls = fake_agy(monkeypatch, "No MCP servers configured.\n")
    assert brain.ensure_agy_mcp()
    assert calls == [["mcp", "list"], ["mcp", "add", "jarvis", URL]]
    assert brain.ensure_agy_mcp() and len(calls) == 2          # checked once per process


def test_leaves_a_correct_entry_alone(monkeypatch):
    calls = fake_agy(monkeypatch, f"NAME    TYPE  STATUS   COMMAND/URL\njarvis  http  enabled  {URL}\n")
    assert brain.ensure_agy_mcp()
    assert calls == [["mcp", "list"]]


def test_fixes_a_disabled_or_wrong_port_entry(monkeypatch):
    for listed in (f"jarvis  http  disabled  {URL}\n", "jarvis  http  enabled  http://127.0.0.1:1/mcp\n"):
        calls = fake_agy(monkeypatch, listed)
        assert brain.ensure_agy_mcp()
        assert calls[-1] == ["mcp", "add", "jarvis", URL]


def test_agy_missing_is_not_fatal(monkeypatch):
    def run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 30)

    monkeypatch.setattr(brain.subprocess, "run", run)
    monkeypatch.setattr(brain, "_agy_mcp_url", "")
    assert not brain.ensure_agy_mcp()
    assert brain._agy_mcp_url == ""                            # tried again next start


def test_antigravity_brain_registers_tools_before_starting(monkeypatch):
    order = []
    monkeypatch.setattr(brain, "ensure_agy_mcp", lambda: order.append("mcp") or True)
    monkeypatch.setattr(accounts, "active_engine", lambda default: "antigravity")
    monkeypatch.setattr(accounts, "active_email", lambda: "a@b.c")

    async def fake_exec(*cmd, **kw):
        order.append(cmd[0])
        return NS(pid=1)

    monkeypatch.setattr(brain.asyncio, "create_subprocess_exec", fake_exec)
    asyncio.run(brain.Brain("chat").start())
    assert order == ["mcp", brain.AGY_CLI]


def test_guest_and_group_brains_never_run_on_agy(monkeypatch):
    monkeypatch.setattr(accounts, "active_engine", lambda default: "antigravity")
    assert brain.Brain("chat")._engine() == "antigravity"
    assert brain.Brain("guest", prompt="x")._engine() == "claude"
    assert brain.Brain("group", prompt="x")._engine() == "claude"
