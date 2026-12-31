"""A ticket queued again after a pause starts at once; the "just finished" guard stays for all others (ticket d73278d5)."""
import asyncio
import json

import pytest

from core import runner
from core.board import Ticket

REF = "c1"


def card(jarvis="Queued"):
    return Ticket(page_id=f"p-{REF}", ref=REF, project="A", title="t", status="", jarvis=jarvis, note="", sprint="", url="u")


@pytest.fixture
def work(monkeypatch, tmp_path):
    """work(paused, stopped, board_ok) runs one ticket to its end; returns the runner and what it saw during the board write."""
    def run(paused=False, stopped=False, board_ok=True, queued_meanwhile=False):
        seen = {}
        events = [{"type": "system", "subtype": "init", "session_id": "s1"}]
        if not stopped:
            events.append({"type": "result", "is_error": False, "result": "All done.", "session_id": "s1"})

        class Proc:
            def __init__(self, out):
                out.write(b"".join(json.dumps(e).encode() + b"\n" for e in events))
                self.returncode, self.pid = 0, 1

            async def wait(self):
                return self.returncode

        async def exec_(*cmd, **kw):
            return Proc(kw["stdout"])

        async def nothing(*a, **kw):
            pass

        async def no_lines(pid):            # never the real Notion
            return []

        async def unqueue(t, reason):
            seen["marked_during_write"] = REF in r.finished
            seen["picked_during_write"] = r.pick([card()])
            if not board_ok:
                raise RuntimeError("board unreachable")
            seen["unqueued"] = True

        async def find(ref):            # what the board holds at the end of the cleanup
            return card("Queued" if queued_meanwhile else "Working")

        monkeypatch.setattr(runner.board, "update", nothing)
        monkeypatch.setattr(runner.board, "append_log", nothing)
        monkeypatch.setattr(runner.board, "body_lines", no_lines)
        monkeypatch.setattr(runner.board, "unqueue", unqueue)
        monkeypatch.setattr(runner.board, "find", find)
        monkeypatch.setattr(runner.board, "startable", lambda t: True)
        monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", exec_)
        monkeypatch.setattr(runner, "project_dirs", lambda p: [tmp_path])
        monkeypatch.setattr(runner, "SHOTS", tmp_path)
        monkeypatch.setattr(runner, "LOGS", tmp_path)
        monkeypatch.setattr(runner, "SESSIONS", tmp_path / "sessions.json")
        monkeypatch.setattr(runner, "project_stopped", lambda p: False)
        monkeypatch.setattr(runner.accounts, "active_engine", lambda *a, **k: "claude")
        r = runner.Runner(nothing)
        if stopped:
            r.stop_reasons[REF] = "paused in the app"
        if paused:
            r.paused_refs.add(REF)
        asyncio.run(asyncio.wait_for(r._work(card()), 15))
        return r, seen
    return run


def test_paused_ticket_queued_again_starts_at_once(work):
    r, seen = work(paused=True, stopped=True)
    assert seen == {"marked_during_write": True, "picked_during_write": [], "unqueued": True}     # guarded until the board has the stop
    assert [t.ref for t in r.pick([card()])] == [REF]
    assert "s1" in runner.SESSIONS.read_text()                                  # and it still continues its session


def test_pause_the_board_did_not_take_keeps_the_guard(work):
    r, _ = work(paused=True, stopped=True, board_ok=False)
    assert REF in r.finished and r.pick([card()]) == []


def test_finished_ticket_keeps_the_guard(work):
    r, _ = work()
    assert REF in r.finished and r.pick([card()]) == []


def test_queue_pressed_during_the_pause_cleanup_is_kept(work):
    """The app accepts Queue once the worker has left the running list, while the pause is still being written."""
    r, seen = work(paused=True, stopped=True, queued_meanwhile=True)
    assert "unqueued" not in seen                                               # the press is not erased
    assert [t.ref for t in r.pick([card()])] == [REF]                           # and it starts at once
