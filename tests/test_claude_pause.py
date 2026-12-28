"""Claude usage pause: off by default (ticket 8b08295d), opt-in via CLAUDE_PAUSE_AT (ticket b9f896e7)."""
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


@pytest.fixture
def pause_at_80(monkeypatch):
    monkeypatch.setattr(u, "PAUSE_AT", 0.8)


def live(monkeypatch, five, week=0.1, five_reset=None, week_reset=None):
    now = time.time()
    data = {"five_hour": {"util": five, "resets_at": five_reset or now + 3600},
            "seven_day": {"util": week, "resets_at": week_reset or now + 3 * 86400}, "seen_at": now}
    monkeypatch.setattr(u, "_claude_live", {"data": data, "at": now})       # fresh: no refresh is started


def test_default_pause_is_off(monkeypatch):
    assert u.PAUSE_AT == 0.0
    reset = time.time() + 3600
    for five, week in ((0.8, 0.2), (0.85, 0.99), (0.99, 0.99)):
        live(monkeypatch, five, week=week, five_reset=reset, week_reset=reset + 86400)
        assert u.claude_over() == {}
    u.observe({"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": 0.95, "resetsAt": reset, "status": "allowed_warning"},
        "seven_day": {"utilization": 0.99, "resetsAt": reset + 86400, "status": "allowed_warning"}}})
    assert u.claude_over() == {}


def test_80_to_99_neither_stops_workers_nor_holds_queue(monkeypatch, on_claude):
    reset = time.time() + 3600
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

    warn_notes = u.observe({"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": 0.92, "resetsAt": reset, "status": "allowed_warning"},
        "seven_day": {"utilization": 0.99, "resetsAt": reset + 86400, "status": "allowed_warning"}}})
    assert len(warn_notes) == 1 and warn_notes[0].startswith("⚠️") and "92%" in warn_notes[0]

    async def go():
        r = runner.Runner(lambda *a: None)
        r._launch = lambda t: started.append(t.ref)
        claude = FakeProc()
        r.procs = {"c1": claude}
        r.worker_info = {"c1": {"engine": "claude"}}
        live(monkeypatch, 0.85, week=0.99, five_reset=reset, week_reset=reset + 86400)
        await r._tick()
        assert not claude.terminated and r.limit_stops == {}
        assert u.claude_pause() == {} and r.wait_reason == ""
        assert notes == [] and started == ["q1"]

    asyncio.run(go())


def test_previously_paused_tickets_start_again_with_pause_off(monkeypatch, on_claude):
    until = time.time() + 3600
    u.start_claude_pause({"kind": "5-hour", "util": 0.85, "until": until}, ["q1"])
    runner.USAGE_LIMIT.write_text(json.dumps({"refs": ["q1"], "engine": "Claude"}))
    live(monkeypatch, 0.88)
    assert "paused" not in u.current_status()["claude"]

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
        r._launch = lambda t: started.append(t.ref)
        await r._tick()
        assert u.claude_pause() == {}
        assert started == ["q1"]
        assert len(notes) == 1 and notes[0] == "▶️ Claude's usage pause is off. Workers are running again."

    asyncio.run(go())


def test_over_reads_the_newest_window(monkeypatch, pause_at_80):
    live(monkeypatch, 0.5)
    assert u.claude_over() == {}
    live(monkeypatch, 0.8)
    over = u.claude_over()
    assert over["kind"] == "5-hour" and over["util"] == 0.8
    week_reset = time.time() + 2 * 86400
    live(monkeypatch, 0.85, week=0.9, week_reset=week_reset)
    assert u.claude_over() == {"kind": "weekly", "util": 0.9, "until": week_reset}   # the longer one holds it


def test_over_from_the_workers_rate_limit_events(monkeypatch, pause_at_80):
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


def test_no_separate_80_warning_when_workers_pause(monkeypatch, on_claude, pause_at_80):
    r = time.time() + 3600
    win = {"unifiedWindows": {"five_hour": {"utilization": 0.82, "resetsAt": r, "status": "allowed"}}}
    assert u.observe(win) == []                                   # the pause note says it instead


def test_pause_and_resume_notes_once_each(monkeypatch, pause_at_80):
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


def test_tick_stops_claude_workers_holds_queue_then_resumes(monkeypatch, on_claude, pause_at_80):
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


def test_stopped_worker_goes_back_to_queued_and_continues(monkeypatch, tmp_path, pause_at_80):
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
    r.limit_stops["c1"] = (until, "pause")
    card = Ticket(page_id="p-c1", ref="c1", project="A", title="t", status="", jarvis="Queued", note="", sprint="", url="u")
    asyncio.run(r._work(card))
    assert writes[-1]["jarvis"] == "Queued" and "80%" in writes[-1]["note"]
    assert not any(w.get("jarvis") == "Failed" for w in writes) and told == [] and "c1" not in r.limit_stops
    state = json.loads(runner.USAGE_LIMIT.read_text())
    assert state["refs"] == ["c1"] and "until" not in state          # no hard hold: the 80% check holds the queue


def test_status_shows_the_pause_on_the_claude_card(monkeypatch, pause_at_80):
    live(monkeypatch, 0.85)
    until = time.time() + 3600
    u.start_claude_pause({"kind": "5-hour", "util": 0.85, "until": until})
    card = u.current_status()["claude"]
    assert card["paused"]["until"] == until and card["paused"]["at"] == 0.8 and card["paused"]["until_str"]


# --- Sanjar's addition: "do not stop them completely, it should switch to gemini if freed usage" ---------------

def gemini_tick(monkeypatch, switch_result):
    """One tick at Claude 82% in Claude fallback; check_available_after_limit returns `switch_result`."""
    monkeypatch.setattr(u, "PAUSE_AT", 0.8)
    engine = {"now": "claude"}
    monkeypatch.setattr(runner.accounts, "active_engine", lambda *a, **k: engine["now"])
    monkeypatch.setattr(runner.accounts, "configured_engine", lambda *a, **k: "antigravity")
    monkeypatch.setattr(runner.accounts, "is_claude_fallback", lambda *a, **k: engine["now"] == "claude")
    calls = []

    async def check(probe_early=False, probe_all=False):
        calls.append(probe_all)
        if probe_all and switch_result:
            engine["now"] = "antigravity"
            return switch_result
        return None

    monkeypatch.setattr(runner.accounts, "check_available_after_limit", check)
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
    live(monkeypatch, 0.82)
    r = runner.Runner(lambda *a: None)
    r._launch = lambda t: started.append(t.ref)
    claude = FakeProc()
    r.procs = {"c1": claude}
    r.worker_info = {"c1": {"engine": "claude"}}
    asyncio.run(r._tick())
    return r, claude, notes, started, calls


def test_at_80_with_a_free_gemini_account_it_switches_and_keeps_working(monkeypatch):
    sw = NS(switched=True, newly_switched=True, new_email="b@gmail.com", synced_nodes=[])
    r, claude, notes, started, calls = gemini_tick(monkeypatch, sw)
    assert True in calls
    assert claude.terminated and r.limit_stops["c1"] == (0.0, "gemini")      # moves to Gemini, no wait
    assert started == ["q1"] and not u.claude_pause()                          # the queue keeps going
    assert len(notes) == 1 and "switched to Gemini" in notes[0] and "c1" in notes[0]


def test_at_80_with_no_free_gemini_account_it_pauses(monkeypatch):
    r, claude, notes, started, calls = gemini_tick(monkeypatch, None)
    assert True in calls and claude.terminated and r.limit_stops["c1"][1] == "pause"
    assert started == [] and "no Gemini account is free" in r.wait_reason
    assert len(notes) == 1 and notes[0].startswith("⏸") and "No Gemini account" in notes[0]


def test_the_gemini_check_is_not_repeated_every_tick(monkeypatch):
    r, claude, notes, started, calls = gemini_tick(monkeypatch, None)
    n = len([c for c in calls if c])
    asyncio.run(r._tick())
    assert len([c for c in calls if c]) == n                                 # next look after GEMINI_CHECK_EVERY
    r._gemini_checked -= runner.GEMINI_CHECK_EVERY + 1
    asyncio.run(r._tick())
    assert len([c for c in calls if c]) == n + 1


def test_moved_worker_is_queued_again_at_once(monkeypatch, tmp_path, pause_at_80):
    writes = []

    async def update(t, **kw):
        writes.append(kw)

    async def append_log(pid, lines):
        pass

    class Proc:
        def __init__(self, out):
            out.write(json.dumps({"type": "system", "subtype": "init", "session_id": "s1"}).encode() + b"\n")
            self.returncode, self.pid = 0, 1

        async def wait(self):
            return self.returncode

    async def exec_(*cmd, **kw):
        return Proc(kw["stdout"])

    async def notify(c, kind, text, photos):
        pass

    monkeypatch.setattr(runner.board, "update", update)
    monkeypatch.setattr(runner.board, "append_log", append_log)
    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", exec_)
    monkeypatch.setattr(runner, "project_dirs", lambda p: [tmp_path])
    monkeypatch.setattr(runner, "SHOTS", tmp_path)
    monkeypatch.setattr(runner, "LOGS", tmp_path)
    monkeypatch.setattr(runner, "SESSIONS", tmp_path / "sessions.json")
    r = runner.Runner(notify)
    r.limit_stops["c1"] = (0.0, "gemini")
    card = Ticket(page_id="p-c1", ref="c1", project="A", title="t", status="", jarvis="Queued", note="", sprint="", url="u")
    asyncio.run(r._work(card))
    assert writes[-1]["jarvis"] == "Queued" and "Gemini" in writes[-1]["note"]
    assert "until" not in json.loads(runner.USAGE_LIMIT.read_text())


def test_probe_all_finds_a_gemini_account_still_marked_limited(monkeypatch):
    from core import accounts
    from tests.test_claude_fallback import _seed_store
    _seed_store(monkeypatch, ["a@gmail.com", "b@gmail.com"])
    monkeypatch.setattr(accounts, "_sync_to_cluster", lambda: asyncio.sleep(0, result=[]))
    now = time.time()
    st = accounts.load_store()
    st["fallback_engine"] = "claude"
    for e in st["accounts"].values():
        e["limited_until"] = now + 3 * 86400                       # both marked limited until the weekly reset
    accounts.save_store(st)
    free = {"a@gmail.com": False, "b@gmail.com": True}

    async def probe(timeout=20.0):
        email = accounts.read_os_credential()["id_token_email"]
        if free[email]:
            return {"gemini_5h": {"remaining": 0.9, "resets_at": now + 3600},
                    "gemini_weekly": {"remaining": 0.5, "resets_at": now + 86400}}
        return {"gemini_5h": {"remaining": 0.9, "resets_at": now + 3600},
                "gemini_weekly": {"remaining": 0.0, "resets_at": now + 86400}}

    monkeypatch.setattr(accounts, "probe_current_quota", probe)
    assert asyncio.run(accounts.check_available_after_limit()) is None      # without probe_all: still waits
    sw = asyncio.run(accounts.check_available_after_limit(probe_all=True))
    assert sw.switched and sw.new_email == "b@gmail.com" and sw.returned_from_fallback
    assert accounts.active_engine("antigravity") == "antigravity"


def test_probe_all_never_switches_on_a_failed_reading(monkeypatch):
    from core import accounts
    from tests.test_claude_fallback import _seed_store
    _seed_store(monkeypatch, ["a@gmail.com"])
    st = accounts.load_store()
    st["fallback_engine"] = "claude"
    st["accounts"]["a@gmail.com"]["limited_until"] = time.time() + 86400
    accounts.save_store(st)

    async def probe(timeout=20.0):
        return None

    monkeypatch.setattr(accounts, "probe_current_quota", probe)
    assert asyncio.run(accounts.check_available_after_limit(probe_all=True)) is None
    assert accounts.active_engine("antigravity") == "claude"
