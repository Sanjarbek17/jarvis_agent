"""Ticket b9f896e7: workers stop when a Claude window reaches 80% and carry on by themselves after it resets."""
import asyncio
import json
import time
from types import SimpleNamespace as NS

import pytest

from core import runner, usagewatch as u
from core.board import Ticket


@pytest.fixture
def on_claude(monkeypatch):
    monkeypatch.setattr(runner.accounts, "active_engine", lambda *a, **k: "claude")
    monkeypatch.setattr(runner.accounts, "configured_engine", lambda *a, **k: "claude")


def live(monkeypatch, five, week=0.1, five_reset=None, week_reset=None):
    now = time.time()
    data = {"five_hour": {"util": five, "resets_at": five_reset or now + 3600},
            "seven_day": {"util": week, "resets_at": week_reset or now + 3 * 86400}, "seen_at": now}
    monkeypatch.setattr(u, "_claude_live", {"data": data, "at": now})       # fresh: no refresh is started


def test_over_reads_the_newest_window(monkeypatch):
    live(monkeypatch, 0.5)
    assert u.claude_over() == {}
    live(monkeypatch, 0.8)
    over = u.claude_over()
    assert over["kind"] == "5-hour" and over["util"] == 0.8
    week_reset = time.time() + 2 * 86400
    live(monkeypatch, 0.85, week=0.9, week_reset=week_reset)
    assert u.claude_over() == {"kind": "weekly", "util": 0.9, "until": week_reset}   # the longer one holds it


def test_over_from_the_workers_rate_limit_events(monkeypatch):
    reset = time.time() + 3600
    u.observe({"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": 0.3, "resetsAt": reset, "status": "allowed"},
        "seven_day": {"utilization": 0.83, "resetsAt": reset + 86400, "status": "allowed_warning"}}})
    over = u.claude_over()
    assert over["kind"] == "weekly" and over["until"] == reset + 86400
    assert u.claude_over(now=reset + 86401) == {}                 # that window has reset since


def test_off_switch(monkeypatch):
    live(monkeypatch, 0.95)
    monkeypatch.setattr(u, "PAUSE_AT", 0)
    assert u.claude_over() == {}


def test_no_separate_80_warning_when_workers_pause(monkeypatch, on_claude):
    r = time.time() + 3600
    win = {"unifiedWindows": {"five_hour": {"utilization": 0.82, "resetsAt": r, "status": "allowed"}}}
    assert u.observe(win) == []                                   # the pause note says it instead


def test_pause_and_resume_notes_once_each(monkeypatch):
    over = {"kind": "5-hour", "util": 0.81, "until": time.time() + 3600}
    note = u.start_claude_pause(over, ["a1"])
    assert note.startswith("⏸") and "81%" in note and "a1" in note
    assert u.start_claude_pause({**over, "util": 0.9}) == ""      # still paused: no second note
    assert u.claude_pause()["refs"] == ["a1"] and u.claude_pause()["util"] == 0.9
    assert u.end_claude_pause().startswith("▶️") and u.end_claude_pause() == ""


class FakeProc:
    def __init__(self):
        self.returncode, self.terminated = None, False

    def terminate(self):
        self.terminated = True

    def check_watchdog(self, now=None):
        return ""


def test_tick_stops_claude_workers_holds_queue_then_resumes(monkeypatch, on_claude):
    tickets = [NS(ref="q1", project="B", due="")]

    async def queued():
        return tickets

    monkeypatch.setattr(runner.board, "queued", queued)
    monkeypatch.setattr(runner.board, "startable", lambda t: True)
    monkeypatch.setattr(runner, "online", lambda: True)
    monkeypatch.setattr(runner.board, "ticket_host", lambda t: "elsewhere")
    monkeypatch.setattr(runner.board, "pinned_to", lambda t: "")
    notes, started = [], []

    async def note(t):
        notes.append(t)

    monkeypatch.setattr(u, "sender", note)

    async def go():
        r = runner.Runner(lambda *a: None)

        async def work(t, adopt=None):
            started.append(t.ref)

        r._work = work
        r._launch = lambda t: started.append(t.ref)
        claude, gemini = FakeProc(), FakeProc()
        r.procs = {"c1": claude, "g1": gemini}
        r.worker_info = {"c1": {"engine": "claude"}, "g1": {"engine": "antigravity"}}
        live(monkeypatch, 0.82)
        await r._tick()
        assert claude.terminated and not gemini.terminated and "c1" in r.limit_stops
        assert started == [] and "80%" in r.wait_reason and len(notes) == 1 and "c1" in notes[0]
        await r._tick()                                           # still over: nothing new
        assert len(notes) == 1 and started == []
        live(monkeypatch, 0.02)                                   # the window reset
        r.procs = {}
        await r._tick()
        assert len(notes) == 2 and notes[1].startswith("▶️") and started == ["q1"]

    asyncio.run(go())


def test_stopped_worker_goes_back_to_queued_and_continues(monkeypatch, tmp_path):
    writes, told = [], []

    async def update(t, **kw):
        writes.append(kw)

    async def append_log(pid, lines):
        pass

    events = [{"type": "system", "subtype": "init", "session_id": "s1"},
              {"type": "assistant", "message": {"content": [{"type": "text", "text": "working on it"}]}}]

    class Proc:
        def __init__(self, out):
            out.write(b"".join(json.dumps(e).encode() + b"\n" for e in events))
            self.returncode, self.pid = 0, 1

        async def wait(self):
            return self.returncode

    async def exec_(*cmd, **kw):
        return Proc(kw["stdout"])

    async def notify(c, kind, text, photos):
        told.append((kind, text))

    monkeypatch.setattr(runner.board, "update", update)
    monkeypatch.setattr(runner.board, "append_log", append_log)
    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", exec_)
    monkeypatch.setattr(runner, "project_dirs", lambda p: [tmp_path])
    monkeypatch.setattr(runner, "SHOTS", tmp_path)
    monkeypatch.setattr(runner, "LOGS", tmp_path)
    monkeypatch.setattr(runner, "SESSIONS", tmp_path / "sessions.json")
    until = time.time() + 3600
    r = runner.Runner(notify)
    r.limit_stops["c1"] = until
    card = Ticket(page_id="p-c1", ref="c1", project="A", title="t", status="", jarvis="Queued", note="", sprint="", url="u")
    asyncio.run(r._work(card))
    assert writes[-1]["jarvis"] == "Queued" and "80%" in writes[-1]["note"]
    assert not any(w.get("jarvis") == "Failed" for w in writes) and told == [] and "c1" not in r.limit_stops
    state = json.loads(runner.USAGE_LIMIT.read_text())
    assert state["refs"] == ["c1"] and "until" not in state          # no hard hold: the 80% check holds the queue


def test_status_shows_the_pause_on_the_claude_card(monkeypatch):
    live(monkeypatch, 0.85)
    until = time.time() + 3600
    u.start_claude_pause({"kind": "5-hour", "util": 0.85, "until": until})
    card = u.current_status()["claude"]
    assert card["paused"]["until"] == until and card["paused"]["at"] == 0.8 and card["paused"]["until_str"]
