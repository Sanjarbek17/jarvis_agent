"""Jarvis files a cause ticket for his own mistake by himself (ticket 7622f672): replays the wrong-server restart."""
import asyncio
from types import SimpleNamespace as NS

import jarvis
from core import board, brain, config, localboard, origin, tools

REPORT = ('[UPDATE] ticket 4fdbfd93 "Restart Jarvis" (Jarvis) is done: restarted namangan, but the live Jarvis '
          'runs on satira; the restart ran on the wrong server')


def _server(monkeypatch, tmp_path):
    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    monkeypatch.setattr(localboard, "_ready", set())
    monkeypatch.setitem(config.PROJECTS, "Jarvis", {"folders": [], "local": True})
    monkeypatch.setattr(board, "boards", lambda: {"Jarvis": "local"})
    monkeypatch.setattr(origin, "FILE", tmp_path / "ticket_origin.json")
    tools.hooks.runner = NS(current={})
    return tools.make_server("Telegram")


def _file(server, **a):
    args = {"short_title": "Restart tickets ran on the wrong server",
            "mistake": "a Restart Jarvis job ran on namangan while the live Jarvis is on satira", **a}
    return str(asyncio.run(server.call_tool("file_own_mistake", args)))


def _causes():
    return [t for t in localboard.tickets("Jarvis")]


def test_wrong_server_restart_files_a_cause_ticket_without_sanjar(monkeypatch, tmp_path):
    s = _server(monkeypatch, tmp_path)
    assert "Filed cause ticket" in _file(s, about_ticket="4fdbfd93")
    [t] = _causes()
    assert t.title.startswith("Why Jarvis erred:") and t.jarvis == "Queued"


def test_no_duplicate_while_one_is_open(monkeypatch, tmp_path):
    s = _server(monkeypatch, tmp_path)
    _file(s, about_ticket="4fdbfd93")
    again = _file(s, short_title="Restart job on wrong server again", about_ticket="4fdbfd93")
    assert "already covers" in again and len(_causes()) == 1
    other = _file(s, short_title="Answered with an old price", mistake="gave a stale number as current")
    assert "Filed cause ticket" in other and len(_causes()) == 2


def test_a_passing_failure_is_no_mistake(monkeypatch, tmp_path):
    s = _server(monkeypatch, tmp_path)
    out = _file(s, mistake="the worker died", noticed="ECONNRESET talking to the node")
    assert "passing failure" in out and _causes() == []


def test_the_rule_is_in_the_lead_s_own_prompts():
    assert "file_own_mistake" in brain.base_prompt()
    assert "file_own_mistake" in jarvis.REPORT_PROMPT


def test_duplicate_needs_prefix_and_a_real_ref():
    from core import selfmistake as sm
    o = [sm.Open("a1", "Other ticket 4fdbfd93 fix"), sm.Open("b2", sm.PREFIX + "Something else", "about 4fdbfd93")]
    assert sm.duplicate(sm.PREFIX + "New words", "4fdbfd93", o) == "b2"
    assert sm.duplicate(sm.PREFIX + "New words", "ab", o) == ""


def test_a_cause_ticket_goes_to_the_builder(monkeypatch):
    import asyncio
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock
    from core import selfmistake as sm
    add = AsyncMock(return_value=NS(ref="n1"))
    monkeypatch.setattr(sm.board, "boards", lambda: {sm.PROJECT: "local"})
    monkeypatch.setattr(sm.board, "all_tickets", AsyncMock(return_value=[]))
    monkeypatch.setattr(sm.board, "add_ticket", add)
    monkeypatch.setattr(sm, "passing", lambda *a: "")
    monkeypatch.setattr(sm.origin, "label", lambda *a: "chat")
    asyncio.run(sm.file("Gave a ticket to the wrong employee", "It chose the Tester", "n", "n", "abc12345", None, "chat"))
    assert add.call_args.kwargs["employee"] == "builder"
