"""Upwork notices and answers through @findjob17_bot: only Sanjar's id counts, and send needs a second tap."""
import asyncio

import pytest

from core import upwork, upwork_bot
from core.config import OWNER_ID


@pytest.fixture
def env(monkeypatch):
    ran, said = [], []

    async def run(*a):
        ran.append(a)
        return "ok"

    async def api(method, **kw):
        said.append((method, kw))
        return {"message_id": 7}
    monkeypatch.setattr(upwork, "run", run)
    monkeypatch.setattr(upwork_bot, "_api", api)
    monkeypatch.setattr(upwork_bot, "LAST", __import__("pathlib").Path("/tmp/uwbot_last_test.json"))
    return ran, said


def msg(text, uid=OWNER_ID, reply=None):
    return {"from": {"id": uid}, "chat": {"id": uid}, "text": text, **({"reply_to_message": {"text": reply}} if reply else {})}


def cb(data, uid=OWNER_ID):
    return {"id": "1", "from": {"id": uid}, "data": data, "message": {"message_id": 3}}


def test_notice_detection():
    assert upwork_bot.is_notice({"text": "New Upwork job (ref 5305)\nletter"})
    assert not upwork_bot.is_notice({"text": "New Upwork job (ref 5305)", "to": 5})
    assert not upwork_bot.is_notice({"text": "hello"})


def test_notice_goes_to_bot_with_buttons(env):
    ran, said = env
    asyncio.run(upwork_bot.send_notice("New Upwork job (ref 5305)\nx"))
    m, kw = said[0]
    assert m == "sendMessage" and kw["chat_id"] == OWNER_ID and "uw:ask:5305" in str(kw["reply_markup"])


def test_send_needs_second_tap_and_nothing_runs_before(env):
    ran, said = env
    asyncio.run(upwork_bot.handle_callback(cb("uw:ask:5305")))
    asyncio.run(upwork_bot.handle_message(msg("send", reply="New Upwork job (ref 5305)")))
    assert ran == []
    asyncio.run(upwork_bot.handle_callback(cb("uw:send:5305")))
    assert ran == [("send", "5305")]


def test_skip_bid_letter_reach_the_right_ref(env):
    ran, _ = env
    asyncio.run(upwork_bot.handle_message(msg("skip", reply="New Upwork job (ref 11)")))
    asyncio.run(upwork_bot.handle_message(msg("bid 15", reply="New Upwork job (ref 12)")))
    asyncio.run(upwork_bot.handle_message(msg("letter: Hi there", reply="New Upwork job (ref 13)")))
    assert ran == [("skip", "11"), ("revise", "12", "", 15.0), ("revise", "13", "Hi there", 0)]


def test_strangers_are_ignored(env):
    ran, said = env
    asyncio.run(upwork_bot.handle_callback(cb("uw:send:5305", uid=999)))
    asyncio.run(upwork_bot.handle_message(msg("send", uid=999)))
    asyncio.run(upwork_bot.handle_callback(cb("uw:skip:5305", uid=999)))
    assert ran == [] and said == []
