"""Ticket b3e5a60b: tickets the lead files on its own (worker-report, [UPDATE], summary, self-check turns) wait while
Sanjar has a report to see first; tickets filed on a turn his own message started are queued at once.
The turn's origin comes from the code that started it (Brain turns, core/origin.py), never from a tool argument."""
import asyncio
from types import SimpleNamespace as NS

import pytest

from core import board, config, grants, localboard, origin, showfirst, tools

ARGS = {"request": "Build the thing the report suggested, in the same project.", "done_when": "It builds."}


@pytest.fixture
def server(monkeypatch, tmp_path):
    monkeypatch.setattr(localboard, "_ready", set())
    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    monkeypatch.setattr(showfirst, "HELD", tmp_path / "held.json")
    monkeypatch.setitem(config.PROJECTS, "Badge App", {"folders": [], "local": True})
    monkeypatch.setitem(config.PROJECTS, "Other App", {"folders": [], "local": True})
    monkeypatch.setattr(board, "boards", lambda: {"Badge App": "local", "Other App": "local"})
    monkeypatch.setattr(origin, "FILE", tmp_path / "ticket_origin.json")
    monkeypatch.setattr(grants, "GRANTS", tmp_path / "grants.json")
    monkeypatch.setattr(tools, "project_stopped", lambda p: "")
    monkeypatch.setattr(localboard.employees, "pick", lambda *a, **k: "builder")
    tools.hooks.runner = NS(current={})
    return tools.make_server("Telegram")


def call(server, name, **args):
    return str(asyncio.run(server.call_tool(name, args)))


def add(server, project="Badge App", task="Follow-up"):
    return call(server, "add_task", project=project, task=task, **ARGS)


def newest(project="Badge App"):
    return sorted(localboard.tickets(project), key=lambda t: t.edited)[-1]


def test_worker_report_turn_parks_and_his_reply_releases(server):
    showfirst.hold("aaaa1111", "Badge App")
    with origin.turn(False):                        # a worker report / [UPDATE] / summary / self-check turn
        out = add(server)
    t = newest()
    assert t.jarvis != "Queued" and "WITHOUT queueing" in out
    assert asyncio.run(showfirst.replied("aaaa1111")) == [t.ref]
    assert localboard.get(t.ref).jarvis == "Queued"


def test_turn_started_by_his_message_queues_at_once(server):
    showfirst.hold("aaaa1111", "Badge App")
    with origin.turn(True):
        out = add(server)
    assert newest().jarvis == "Queued" and "queued it" in out


def test_any_automatic_turn_running_at_the_same_time_parks(server):
    showfirst.hold("aaaa1111", "Badge App")
    with origin.turn(True), origin.turn(False):     # can't tell which one the tool call belongs to: safe side
        add(server)
    assert newest().jarvis != "Queued"


def test_no_hold_means_everything_queues(server):
    with origin.turn(False):
        add(server)
    assert newest().jarvis == "Queued"


def test_other_project_is_not_held(server):
    showfirst.hold("aaaa1111", "Badge App")
    with origin.turn(False):
        add(server, project="Other App")
    assert newest("Other App").jarvis == "Queued"


def test_queue_ticket_on_a_lead_turn_parks_instead_of_queueing(server):
    t = localboard.add_ticket("Badge App", "Idea", "later", queued=False)
    showfirst.hold("aaaa1111", "Badge App")
    with origin.turn(False):
        out = call(server, "queue_ticket", project="Badge App", ticket=t.ref)
    assert "NOT queued" in out and localboard.get(t.ref).jarvis != "Queued"
    assert asyncio.run(showfirst.replied("aaaa1111")) == [t.ref]
    assert localboard.get(t.ref).jarvis == "Queued"


def test_queue_ticket_on_his_turn_queues(server):
    t = localboard.add_ticket("Badge App", "Idea", "later", queued=False)
    showfirst.hold("aaaa1111", "Badge App")
    with origin.turn(True):
        call(server, "queue_ticket", project="Badge App", ticket=t.ref)
    assert localboard.get(t.ref).jarvis == "Queued"


def test_add_to_ticket_does_not_requeue_a_done_ticket_on_a_lead_turn(server):
    t = localboard.add_ticket("Badge App", "Old", "x", queued=False)
    localboard.update(t, jarvis="Done")
    showfirst.hold("aaaa1111", "Badge App")
    with origin.turn(False):
        call(server, "add_to_ticket", project="Badge App", ticket=t.ref, request="Also do the other part of it.")
    assert localboard.get(t.ref).jarvis != "Queued"


def test_move_ticket_follows_the_turn(server):
    showfirst.hold("aaaa1111", "Other App")
    a = localboard.add_ticket("Badge App", "A", "x", queued=True)
    with origin.turn(False):
        out = call(server, "move_ticket", ticket_ref=a.ref, to_project="Other App", reason="wrong board")
    moved = newest("Other App")
    assert moved.jarvis != "Queued", out
    b = localboard.add_ticket("Badge App", "B", "x", queued=True)
    with origin.turn(True):
        call(server, "move_ticket", ticket_ref=b.ref, to_project="Other App", reason="wrong board")
    assert newest("Other App").jarvis == "Queued"


def test_brain_turns_register_their_real_origin():
    from core import brain
    assert not origin.turn_by_sanjar()
    # ask passes the flag on to _ask, which registers it after taking the brain's lock
    flags = []

    async def probe(mode, text, **kw):
        b = brain.Brain(mode)

        async def fake(t, on_step=None, by_sanjar=False):
            flags.append(by_sanjar)
            yield "ok"
        b._ask = fake
        b._needs_rotation = lambda e: False
        async for _ in b.ask(text, **kw):
            pass
    asyncio.run(probe("chat", "hello"))
    asyncio.run(probe("chat", "[UPDATE] ticket x is done"))
    asyncio.run(probe("group", "hello"))
    asyncio.run(probe("chat", "[WORKER REPORT] x", by_sanjar=False))
    assert flags == [True, False, False, False]
