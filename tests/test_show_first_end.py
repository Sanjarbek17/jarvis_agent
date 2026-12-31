"""Ticket b3e5a60b: how a show-first hold ends. Reply, marked Done: parked tickets are queued. Dropped, deleted, taken
off the queue: the hold ends but nothing starts and the lead is told. Moved: the hold follows. No reply: it stays."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from core import board, config, localboard, runner, showfirst


@pytest.fixture(autouse=True)
def state(monkeypatch, tmp_path):
    monkeypatch.setattr(showfirst, "HELD", tmp_path / "held.json")
    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    monkeypatch.setattr(localboard, "_ready", set())
    for p in ("Badge App", "Other App"):
        monkeypatch.setitem(config.PROJECTS, p, {"folders": [], "local": True})
    monkeypatch.setattr(board, "boards", lambda: {"Badge App": "local", "Other App": "local"})
    monkeypatch.setattr(localboard.employees, "pick", lambda *a, **k: "builder")


def held_with_parked():
    h = localboard.add_ticket("Badge App", "Report", "show me first", queued=True)
    localboard.update(h, jarvis="Working")
    showfirst.hold(h.ref, "Badge App")
    p = localboard.add_ticket("Badge App", "Follow-up", "x", queued=True)
    assert p.jarvis != "Queued"
    return h, p


def settle():
    return asyncio.run(showfirst.settle())


def test_no_reply_keeps_the_hold_in_every_live_state():
    h, p = held_with_parked()
    for state in ("Working", "Needs me", "Queued", "Failed"):
        localboard.update(h, jarvis=state)
        assert settle() == [] and showfirst.is_held(h.ref)
    assert localboard.get(p.ref).jarvis != "Queued" and showfirst.is_parked(p.ref)


def test_reply_ends_it_and_queues():
    h, p = held_with_parked()
    assert asyncio.run(showfirst.replied(h.ref)) == [p.ref]
    assert not showfirst.is_held(h.ref) and localboard.get(p.ref).jarvis == "Queued"


def test_marked_done_queues_the_parked_tickets():
    h, p = held_with_parked()
    asyncio.run(board.mark_done(h, "he said so"))
    ev = settle()
    assert ev == [{"held": h.ref, "how": "done", "parked": [p.ref], "project": "Badge App"}]
    assert not showfirst.is_held(h.ref) and localboard.get(p.ref).jarvis == "Queued"


def test_dropped_ends_it_but_parked_stay_unqueued():
    h, p = held_with_parked()
    asyncio.run(board.drop(h, "no longer wanted"))
    ev = settle()
    assert ev[0]["how"] == "dropped" and ev[0]["parked"] == [p.ref]
    assert not showfirst.is_held(h.ref) and localboard.get(p.ref).jarvis != "Queued"
    # the project is not held any more: a new automatic ticket queues
    assert localboard.add_ticket("Badge App", "Later", "y", queued=True).jarvis == "Queued"


def test_deleted_ends_it_but_parked_stay_unqueued():
    h, p = held_with_parked()
    localboard.delete(h.ref)
    ev = settle()
    assert ev[0]["how"] == "dropped" and ev[0]["parked"] == [p.ref]
    assert localboard.get(p.ref).jarvis != "Queued" and not showfirst.is_held(h.ref)


def test_taken_off_the_queue_ends_it_but_parked_stay_unqueued():
    h, p = held_with_parked()
    asyncio.run(board.unqueue(h, "taken off"))
    ev = settle()
    assert ev[0]["parked"] == [p.ref] and localboard.get(p.ref).jarvis != "Queued"
    assert not showfirst.is_held(h.ref)


def test_moved_ticket_keeps_the_hold_on_the_new_ticket():
    h, p = held_with_parked()
    new = asyncio.run(board.move(h, "Other App", "wrong board"))
    assert showfirst.is_held(new.ref) and not showfirst.is_held(h.ref)
    assert settle() == []                       # the dropped original does not end it
    assert localboard.get(p.ref).jarvis != "Queued"
    assert asyncio.run(showfirst.replied(new.ref)) == [p.ref]


def test_lead_is_told_only_when_dropped_not_when_done():
    h, p = held_with_parked()
    asyncio.run(board.drop(h, "x"))
    fake = NS(notify=AsyncMock())
    asyncio.run(runner.Runner._settle_holds(fake))
    (card, kind, text, _), _ = fake.notify.call_args
    assert card.ref == p.ref and kind == "held" and h.ref in text and p.ref in text and "NOT queued" in text
    h2, p2 = held_with_parked()
    asyncio.run(board.mark_done(h2, "ok"))
    fake = NS(notify=AsyncMock())
    asyncio.run(runner.Runner._settle_holds(fake))
    fake.notify.assert_not_called()
    assert localboard.get(p2.ref).jarvis == "Queued"


def test_a_read_that_fails_never_ends_a_hold(monkeypatch):
    h, p = held_with_parked()
    monkeypatch.setattr(localboard, "get", lambda ref: (_ for _ in ()).throw(RuntimeError("db busy")))
    assert settle() == [] and showfirst.is_held(h.ref)
