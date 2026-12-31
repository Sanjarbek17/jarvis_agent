"""Ticket ec9db1d8: a ticket Sanjar wants to see first gets no automatic go-ahead and starts no follow-up before he replies."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from core import autoanswer, localboard, runner, showfirst


@pytest.fixture(autouse=True)
def state(monkeypatch, tmp_path):
    monkeypatch.setattr(showfirst, "HELD", tmp_path / "held.json")
    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    monkeypatch.setattr(runner, "AUTO_ANSWERS", tmp_path / "aa.json")
    monkeypatch.setattr(localboard, "is_local", lambda p: True)
    monkeypatch.setattr(localboard.employees, "pick", lambda *a, **k: "builder")


def test_wording_is_recognised_and_ordinary_text_is_not():
    for t in ("show me the report before building", "Do not adopt a tool yet: Sanjar chooses first.", "[show-first] x"):
        assert showfirst.wants_first(t)
    assert not showfirst.wants_first("Fix the login bug and show it in the app")


def _runner():
    r = runner.Runner.__new__(runner.Runner)
    r.finished = {}
    r._write = AsyncMock()
    r.notify = AsyncMock()
    return r


def test_held_ticket_question_reaches_sanjar_and_files_no_follow_up(monkeypatch):
    got = AsyncMock(return_value={"answer": "Approve", "basis": "x", "needs_sanjar": False, "ask_sanjar": ""})
    monkeypatch.setattr(autoanswer, "answer", got)
    monkeypatch.setattr(autoanswer, "lead_words", AsyncMock(return_value="Sanjar, here is the report you asked to see."))
    card = NS(project="Jarvis", ref="aaaa1111", title="t", url="u", employee="researcher")
    r = _runner()
    assert asyncio.run(r._auto_answer(card, "Go ahead?", "r")) is True      # ordinary: answered by Jarvis
    assert r._write.call_args.kwargs["jarvis"] == "Queued"
    showfirst.hold("aaaa1111")
    got.reset_mock()
    r = _runner()
    assert asyncio.run(r._auto_answer(card, "Go ahead?", "r")) is True      # held: handled, but only toward Sanjar
    got.assert_not_called()
    assert r._write.call_args.kwargs["jarvis"] == "Needs me"
    assert r.notify.call_args.args[1] == "needs_me" and "report you asked" in r.notify.call_args.args[2]
    # a follow-up made meanwhile (handoff, worker, lead) is filed but not queued
    assert localboard.add_ticket("Jarvis", "Test", "from ticket aaaa1111", queued=True).jarvis != "Queued"


def test_follow_up_is_filed_but_not_started_until_he_replies():
    showfirst.hold("aaaa1111")
    follow = localboard.add_ticket("Jarvis", "Test it", "Approved by Jarvis (ticket aaaa1111 follow-up). Run it.", queued=True)
    other = localboard.add_ticket("Jarvis", "Other", "Unrelated work", queued=True)
    assert follow.jarvis != "Queued" and "aaaa1111" in follow.note
    assert other.jarvis == "Queued"
    freed = asyncio.run(showfirst.replied("aaaa1111"))
    assert freed == [follow.ref]
    assert localboard.get(follow.ref).jarvis == "Queued"
    # after his reply the same kind of follow-up starts normally
    assert localboard.add_ticket("Jarvis", "More", "follow-up of ticket aaaa1111", queued=True).jarvis == "Queued"
    assert not showfirst.is_held("aaaa1111")


def test_reply_is_not_undone_by_a_later_start():
    showfirst.hold("aaaa1111")
    asyncio.run(showfirst.replied("aaaa1111"))
    assert showfirst.mark("aaaa1111", "show me the report first") is False
    assert not showfirst.is_held("aaaa1111")


def test_unreferenced_follow_up_of_the_same_project_is_parked():
    showfirst.hold("AAAA1111", "Jarvis")
    follow = localboard.add_ticket("Jarvis", "Build it", "Nothing here names the held ticket", queued=True)
    assert follow.jarvis != "Queued" and "aaaa1111" in follow.note
    assert asyncio.run(showfirst.replied("aaaa1111")) == [follow.ref]
    assert localboard.get(follow.ref).jarvis == "Queued"


def test_ticket_sanjar_asked_for_is_not_parked():
    showfirst.hold("aaaa1111", "Jarvis")
    mine = localboard.add_ticket("Jarvis", "His new request", "Typed by Sanjar himself", queued=True, by_sanjar=True)
    assert mine.jarvis == "Queued"


def test_ticket_for_another_project_is_not_parked():
    showfirst.hold("aaaa1111", "Jarvis")
    assert localboard.add_ticket("Obod", "Unrelated", "other project", queued=True).jarvis == "Queued"


def test_park_and_release_do_not_lose_each_other():
    showfirst.hold("aaaa1111", "Jarvis")
    showfirst.hold("bbbb2222", "Jarvis")
    showfirst.park("aaaa1111", "t1", "Jarvis")
    assert showfirst.release("bbbb2222") == []
    assert showfirst.release("aaaa1111") == [{"ref": "t1", "project": "Jarvis"}]
