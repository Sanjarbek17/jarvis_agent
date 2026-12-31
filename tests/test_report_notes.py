"""Ticket 9d6d3c0b: Jarvis's working note before a tool call plus a final NO_REPLY reached Sanjar as one message
("note\\nNO_REPLY"), because every text chunk of the turn was joined into the reply. On report turns only the text
after the last tool call counts."""
import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from core import brain as brain_mod
from core.brain import is_silent
from tests.test_engine_error_reply import _Proc
from tests.test_reply_channel import _relay


def _turn(*parts):
    """A stream: text parts, with a tool call between them."""
    ev = []
    for i, p in enumerate(parts):
        if i:
            ev.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "x", "input": {}}]}})
        ev.append({"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": p}}, "session_id": "c"})
    ev.append({"type": "result", "result": "", "is_error": False, "session_id": "c"})
    return ev


def _brain(monkeypatch, parts):
    monkeypatch.setattr(brain_mod.memory, "context_for", AsyncMock(return_value=""))
    monkeypatch.setattr(brain_mod.memory, "log_exchange", AsyncMock())

    async def fake_exec(*cmd, **kw):
        return _Proc(_turn(*parts))
    monkeypatch.setattr(brain_mod.asyncio, "create_subprocess_exec", fake_exec)
    return brain_mod.Brain("chat")


def test_note_then_no_reply_is_silent(monkeypatch):
    b = _brain(monkeypatch, ["Duplicate: keep the running one.", "NO_REPLY"])
    assert is_silent(asyncio.run(b.final_reply("[WORKER REPORT] x")))


def test_note_then_real_message_sends_only_the_message(monkeypatch):
    b = _brain(monkeypatch, ["Checking the board.", "The fix is merged, sir."])
    assert asyncio.run(b.final_reply("[WORKER REPORT] x")) == "The fix is merged, sir."


def test_replies_to_sanjar_stay_complete(monkeypatch):
    b = _brain(monkeypatch, ["Let me look.", "Two tickets are running."])
    assert asyncio.run(b.reply("status?")) == "Let me look.\nTwo tickets are running."


def test_relay_sends_nothing_on_any_channel(monkeypatch):
    sent, pushed = [], []

    async def send(tg, to, text, **kw):
        sent.append(text)
    def make(b):
        return _relay(chat=b, tg=None, OWNER_ID=1, is_silent=is_silent, appserver=NS(load_chat=lambda c: {"id": c}, projects_in=lambda r: [], project_chat=lambda p: ""),
                   tgfmt=NS(send=send, md=lambda t: t), app_push=lambda *a: pushed.append(a),
                   send_photos=AsyncMock(), log=logging.getLogger(), Path=Path)
    for kw in ({}, {"app_chat": "c1"}):
        relay = make(_brain(monkeypatch, ["Duplicate: keep the running one.", "NO_REPLY"]))
        asyncio.run(relay("report", **kw))
    assert sent == [] and pushed == []
    asyncio.run(make(_brain(monkeypatch, ["A note.", "It is merged, sir."]))("report"))
    assert sent == ["It is merged, sir."] and pushed and pushed[0][0] == "It is merged, sir."
