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


def test_notice_sent_by_send_message_names_sanjar_as_recipient():
    assert upwork_bot.is_notice({"text": "New Upwork job (ref 8610)\nx", "to": OWNER_ID})


def test_long_notice_second_part_follows_to_bot(env):
    ran, said = env
    asyncio.run(upwork_bot.send_notice("New Upwork job (ref 8610)\n" + "x" * 3880))
    rest = {"text": "rest of the letter", "to": OWNER_ID}
    assert upwork_bot.is_continuation(rest)
    asyncio.run(upwork_bot.send_more(rest["text"]))
    assert "reply_markup" not in said[-1][1]
    assert not upwork_bot.is_continuation(rest)          # that was the last part
    assert not upwork_bot.is_continuation({"text": "hi", "to": 5})


def test_short_notice_does_not_pull_in_next_message(env):
    asyncio.run(upwork_bot.send_notice("New Upwork job (ref 1)\nshort"))
    assert not upwork_bot.is_continuation({"text": "unrelated", "to": OWNER_ID})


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


JOB = "~02" + "1" * 19


@pytest.fixture
def mac(monkeypatch):
    calls, answer = [], {"ok": True, "text": "exit 0\nmarked"}

    async def call(op, timeout=60, **kw):
        calls.append(kw["script"])
        return answer
    monkeypatch.setattr(upwork_bot, "IS_MAC", False)
    monkeypatch.setattr(upwork_bot.maclink, "call", call)
    return calls, answer


@pytest.mark.parametrize("act,word,undo", [("ap", "applied", "sk"), ("sk", "skipped", "ap")])
def test_hunter_buttons_mark_the_job_and_offer_undo(env, mac, act, word, undo):
    ran, said = env
    asyncio.run(upwork_bot.handle_callback(cb(f"{act}:{JOB}")))
    assert f"outcomes.mjs {word} '{JOB}'" in mac[0][0]
    assert ran == []                                             # never an Upwork action
    assert [m for m, _ in said] == ["answerCallbackQuery", "editMessageReplyMarkup"]
    assert f"{undo}:{JOB}" in str(said[1][1]["reply_markup"])


@pytest.mark.parametrize("answer", [{"ok": False, "error": "The Mac isn't connected"},
                                    {"ok": True, "text": "exit 1\nError: 'x' matched 0 entries\n" + "    at node\n" * 90}])
def test_hunter_button_that_was_not_saved_says_so_and_keeps_the_buttons(env, mac, answer):
    mac[1].clear()
    mac[1].update(answer)
    asyncio.run(upwork_bot.handle_callback(cb(f"ap:{JOB}")))
    assert [m for m, _ in env[1]] == ["answerCallbackQuery", "sendMessage"]
    said = env[1][1][1]["text"]
    assert "Not marked" in said and ("isn't connected" in said or "isn't in the hunter's log" in said)


def test_hunter_buttons_ignore_strangers_and_odd_ids(env, mac):
    asyncio.run(upwork_bot.handle_callback(cb(f"ap:{JOB}", uid=999)))
    asyncio.run(upwork_bot.handle_callback(cb(f"ap:{JOB}'; rm x")))
    asyncio.run(upwork_bot.handle_callback(cb("noop")))
    assert mac[0] == []


def test_resend_shows_only_that_waiting_job():
    from scripts.upwork_resend import notice
    d = {str(i): {"kind": "job", "ref": r, "title": f"T{r}", "url": "u", "shown": f"letter {r}", "status": s, "params": {}}
         for i, (r, s) in enumerate([("7530", "waiting"), ("5305", "waiting"), ("6450", "waiting"), ("1111", "sent")])}
    text = notice(d, "5305")
    assert upwork_bot.is_notice({"text": text}) and "letter 5305" in text
    assert "7530" not in text and "6450" not in text
    assert notice(d, "1111") == "" and notice(d, "9999") == ""
