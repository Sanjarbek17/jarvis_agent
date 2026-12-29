"""Upwork notices and answers through @findjob17_bot: only Sanjar's id counts, and send needs a second tap."""
import asyncio
import os
import time

import pytest

from core import upwork, upwork_bot
from core.config import OWNER_ID


@pytest.fixture
def env(monkeypatch):
    ran, said = [], []

    async def run(*a):
        ran.append(a)
        return "Skipped: Job. Nothing was sent, no Connects spent." if a[0] == "skip" else "ok"

    async def api(method, **kw):
        said.append((method, kw))
        return {"message_id": 7}
    async def summary(text):
        return "📌 A job.\n✍️ An offer."
    monkeypatch.setattr(upwork, "run", run)
    monkeypatch.setattr(upwork_bot, "summarize", summary)
    monkeypatch.setattr(upwork_bot, "_api", api)
    monkeypatch.setattr(upwork_bot, "FULL", __import__("pathlib").Path("/tmp/uwbot_full_test"))
    monkeypatch.setattr(upwork_bot, "LAST", __import__("pathlib").Path("/tmp/uwbot_last_test.json"))
    monkeypatch.setattr(upwork_bot, "PENDING", __import__("pathlib").Path("/tmp/uwbot_pending_test.json"))
    upwork_bot.PENDING.unlink(missing_ok=True)
    for f in upwork_bot.FULL.glob("*.txt") if upwork_bot.FULL.exists() else []:
        f.unlink()
    return ran, said


def _full(ref):
    return upwork_bot._load_full(ref)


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
    assert len(said) == 1                                # one short message; the rest waits behind 📄
    assert _full("8610").endswith("rest of the letter")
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


OLD = ("New Upwork job (ref 8610): AI Automation Engineer | n8n, Make. com, Zapier, GoHighLevel\n"
       "https://www.upwork.com/jobs/~022137946868137998610?utm_campaign=LLM_claude_MCP_jobpost&utm_source=claude\n\n"
       "Budget: $15-30/hr | Proposals: 5 to 10\nWhy: Fits the n8n work\nKnow before: client is new\n\n"
       "--- the client gets ---\nCover letter:\nHi Lucas, " + "words " * 200 + "\n\nSanjar\n\nBid: $5\n\n"
       "Portfolio projects:\n- A\n\nConnects: 14 (balance 65)\n--- end ---\n\nNot sent. Reply here: send, skip, or what to change.")


def test_short_notice_is_short_and_clean():
    short = upwork_bot.shorten(OLD)
    assert short.index("<blockquote expandable>") < 400 and short.endswith("</blockquote>") and len(short) < 4000
    assert "(ref 8610)" in short and "Bid $5" in short and "14 Connects" in short
    assert "utm_" not in short and "?" not in short.split("🔗")[1].split("\n")[0]
    assert "balance" not in short and upwork_bot.REF.search(short).group(1) == "8610"


def test_full_text_and_bid_behind_buttons(env):
    ran, said = env
    asyncio.run(upwork_bot.send_notice(OLD))
    assert "uw:full:8610" in str(said[0][1]["reply_markup"])
    asyncio.run(upwork_bot.handle_callback(cb("uw:full:8610")))
    assert "Bid: $5" in "".join(kw["text"] for m, kw in said[1:] if m == "sendMessage")
    assert ran == []
    said.clear()
    asyncio.run(upwork_bot.handle_callback(cb("uw:ask:8610")))      # the send question shows the letter + bid first
    sent = [kw for m, kw in said if m == "sendMessage"]
    assert "Bid: $5" in sent[-2]["text"] and "uw:send:8610" in str(sent[-1]["reply_markup"])
    assert ran == []


DAY = 24 * 3600


def test_job_unanswered_for_a_day_is_skipped_and_its_button_removed(env):
    ran, said = env
    asyncio.run(upwork_bot.send_notice("New Upwork job (ref 111)\nx"))
    asyncio.run(upwork_bot.send_notice("New Upwork job (ref 222)\nx"))
    upwork_bot._mark("111", sent=time.time() - DAY - 5)
    upwork_bot._mark("222", sent=time.time() - DAY + 600)            # younger: untouched
    said.clear()
    assert asyncio.run(upwork_bot.expire_old()) == ["111"]
    assert ran == [("skip", "111")]                                  # never a send
    assert said[0][0] == "editMessageReplyMarkup" and said[0][1]["message_id"] == 7
    assert asyncio.run(upwork_bot.expire_old()) == []                # not skipped twice
    assert ran == [("skip", "111")]


def test_resend_does_not_restart_the_clock(env):
    asyncio.run(upwork_bot.send_notice("New Upwork job (ref 333)\nx"))
    upwork_bot._mark("333", sent=time.time() - DAY - 5)
    asyncio.run(upwork_bot.send_notice("New Upwork job (ref 333)\nx"))
    assert asyncio.run(upwork_bot.expire_old()) == ["333"]


def test_first_notice_with_a_known_time_keeps_that_time(env):
    t = time.time() - DAY - 5                        # sent earlier in the old format: no saved full text yet
    upwork_bot._mark("334", sent=t)
    asyncio.run(upwork_bot.send_notice("New Upwork job (ref 334)\nx"))
    assert upwork_bot._pending()["334"]["sent"] == t


def test_answered_or_midsend_jobs_never_expire(env):
    ran, _ = env
    for r in ("444", "555", "666"):
        asyncio.run(upwork_bot.send_notice(f"New Upwork job (ref {r})\nx"))
        upwork_bot._mark(r, sent=time.time() - 2 * DAY)
    upwork_bot.mark_done("444")
    asyncio.run(upwork_bot.handle_callback(cb("uw:ask:555")))        # "Send?" question is open
    ran.clear()
    asyncio.run(upwork_bot.expire_old())
    assert ran == [("skip", "666")]


def test_failed_skip_is_retried_later(env, monkeypatch):
    asyncio.run(upwork_bot.send_notice("New Upwork job (ref 777)\nx"))
    upwork_bot._mark("777", sent=time.time() - 2 * DAY)

    for answer in ("UNCLEAR: it broke", "NOT DONE: no waiting job matches '777'", "ok", "",
                   "Upwork isn't set up on the server"):
        async def bad(*a, answer=answer):
            return answer
        monkeypatch.setattr(upwork, "run", bad)
        assert asyncio.run(upwork_bot.expire_old()) == []
        assert not upwork_bot._pending()["777"].get("done")      # only act.py's "Skipped:" counts


def test_old_waiting_job_without_record_uses_its_saved_time(env):
    upwork_bot._save_full("888", "New Upwork job (ref 888)\nx")
    old = time.time() - 2 * DAY
    os.utime(upwork_bot._full_path("888"), (old, old))
    assert asyncio.run(upwork_bot.expire_old()) == ["888"]


def test_full_proposal_is_folded_with_summary_and_never_cut(env):
    ran, said = env
    long_letter = " ".join(f"w{i}" for i in range(3000))              # far more than one message
    asyncio.run(upwork_bot.send_notice("New Upwork job (ref 9)\n--- the client gets ---\nCover letter:\n" + long_letter
                                       + "\n\nBid: $5\n--- end ---"))
    assert "📌 A job." in said[0][1]["text"] and said[0][1]["text"].index("📌") < said[0][1]["text"].index("<blockquote")
    said.clear()
    asyncio.run(upwork_bot.handle_callback(cb("uw:full:9")))
    msgs = [kw["text"] for m, kw in said if m == "sendMessage"]
    assert len(msgs) > 1 and msgs[0].startswith("📌 A job.") and all(len(t) < 4096 for t in msgs)
    assert all("<blockquote expandable>" in t and t.endswith("</blockquote>") for t in msgs)
    import html, re
    body = "".join(html.unescape(re.search(r"<blockquote expandable>[^\n]*\n(.*)</blockquote>", t, re.S).group(1)) for t in msgs)
    assert body == upwork_bot._load_full("9")                          # word for word
    assert all(kw.get("parse_mode") == "HTML" for m, kw in said if m == "sendMessage")


def test_revised_proposal_is_folded_too(env):
    ran, said = env
    asyncio.run(upwork_bot.handle_message(msg("bid 12", reply="job (ref 9)")))
    sent = [kw for m, kw in said if m == "sendMessage"][-1]
    assert sent["text"].startswith("📌 A job.") and "<blockquote expandable>" in sent["text"] and "uw:ask:9" in str(sent["reply_markup"])
