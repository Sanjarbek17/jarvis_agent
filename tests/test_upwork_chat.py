"""Sanjar answers Upwork jobs in Jarvis's chat: the tool passes his decision on, and only with his words."""
import asyncio

import pytest

from core import tools, upwork


@pytest.fixture
def ran(monkeypatch):
    calls = []

    async def run(*a):
        calls.append(a)
        return "ok"
    monkeypatch.setattr(upwork, "run", run)
    return calls


def call(**kw):
    return str(asyncio.run(tools.make_server("Telegram").call_tool("upwork_decide", kw)))


def test_his_answer_is_passed_on(ran):
    call(action="Send", ref="5054", sanjar_words="send it")
    call(action="revise", ref="5054", sanjar_words="bid 15", bid=15)
    assert ran == [("send", "5054", "", 0), ("revise", "5054", "", 15)]


@pytest.mark.parametrize("kw", [dict(action="send", sanjar_words=" "), dict(action="apply", sanjar_words="yes"),
                                dict(action="reply", sanjar_words="yes")])
def test_nothing_runs_without_his_words_or_a_known_action(ran, kw):
    call(ref="5054", **kw)
    assert ran == []


def test_groups_and_guests_have_no_upwork_tools():
    for source in ("Group", "Guest"):
        names = [t.name for t in asyncio.run(tools.make_server(source).list_tools())]
        assert not [n for n in names if "upwork" in n]


def test_says_so_where_upwork_isnt_set_up(monkeypatch, tmp_path):
    monkeypatch.setattr(upwork, "STATE", tmp_path / "none")
    assert "Nothing was done" in asyncio.run(upwork.run("send", "5054"))


def test_a_crash_is_reported_as_unclear(monkeypatch, tmp_path):
    act = tmp_path / "act.py"
    act.write_text("import sys; sys.exit('boom')")
    monkeypatch.setattr(upwork, "ACT", act)
    monkeypatch.setattr(upwork, "STATE", tmp_path)
    assert asyncio.run(upwork.run("send", "5054")).startswith("UNCLEAR")
