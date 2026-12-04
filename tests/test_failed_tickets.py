"""Ticket 01bca363: failed or stale tickets don't sit on the board. A failure whose cause passes (a restart, an
overloaded API, the network) is queued again by the runner itself; any other failure is told to Sanjar at once;
a stopped project's open tickets leave the queue and none of its tickets start."""
import asyncio
import json
import time
from types import SimpleNamespace as NS

from core import config, runner
from core.board import Ticket

from tests.test_usage_limit import run_worker


def card(ref="j-1", project="AI English Teacher", jarvis="Queued", note=""):
    return Ticket(page_id=f"p-{ref}", ref=ref, project=project, title="t", status="", jarvis=jarvis,
                  note=note, sprint="", url="u")


def failing(text):
    return [{"type": "system", "subtype": "init", "session_id": "s1"},
            {"type": "result", "result": text, "is_error": True}]


OVERLOADED = 'API Error: 529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}'


def test_passing_cause():
    assert "overloaded" in runner.passing_cause(OVERLOADED)
    assert "network" in runner.passing_cause("API Error: Connection error. (ECONNRESET)")
    assert "restarted" in runner.passing_cause("Worker exited with code -15.")
    assert "network" in runner.passing_cause("ssh: connect to host namangan port 22: Connection timed out")
    assert runner.passing_cause("Worker exited with code 1.") == ""
    assert runner.passing_cause("Tests fail: AssertionError in test_login") == ""
    # a long summary that only mentions the network early on is not a passing failure
    assert runner.passing_cause("Added a retry for connection errors (ECONNRESET).\n" + "x" * 800 + "\nBuild broke.") == ""


def test_passing_failure_is_queued_again_then_reported(monkeypatch, tmp_path):
    for n in (1, 2):
        writes, told, _ = run_worker(monkeypatch, tmp_path, failing(OVERLOADED))
        assert writes[-1]["jarvis"] == "Queued" and f"({n}/2)" in writes[-1]["note"]
        assert not any(w.get("jarvis") == "Failed" for w in writes) and told == []
    writes, told, _ = run_worker(monkeypatch, tmp_path, failing(OVERLOADED))     # third time: it's told
    assert writes[-1]["jarvis"] == "Failed"
    assert told and told[0][0] == "failed" and "queued again 2 time(s)" in told[0][1]
    done = [{"type": "result", "result": "All done.", "is_error": False}]
    run_worker(monkeypatch, tmp_path, done)                                       # done: retries count again
    assert json.loads(runner.RETRIED.read_text()) == {}


def test_real_failure_is_reported_at_once(monkeypatch, tmp_path):
    writes, told, _ = run_worker(monkeypatch, tmp_path, failing("Tests fail: AssertionError in test_login"))
    assert writes[-1]["jarvis"] == "Failed" and told[0][0] == "failed"


def test_failure_while_offline_is_queued_again(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "online", lambda timeout=3: False)
    writes, told, _ = run_worker(monkeypatch, tmp_path, failing("Worker exited with code 1."))
    assert writes[-1]["jarvis"] == "Queued" and "network" in writes[-1]["note"] and told == []


def test_failed_tickets_on_the_board_are_retried(monkeypatch):
    board_failed = [card("a", note="...\nWorker exited with code -9."), card("b", note="Tests fail."),
                    card("c", project="Stopped", note=OVERLOADED)]
    writes = []

    async def with_jarvis(state):
        return board_failed if state == "Failed" else []

    async def update(t, **kw):
        writes.append((t.ref, kw))

    async def append_log(pid, lines):
        pass

    monkeypatch.setattr(runner.board, "with_jarvis", with_jarvis)
    monkeypatch.setattr(runner.board, "update", update)
    monkeypatch.setattr(runner.board, "append_log", append_log)
    monkeypatch.setattr(runner, "project_stopped", lambda p: "done with it" if p == "Stopped" else "")

    async def notify(*a):
        pass

    r = runner.Runner(notify)
    asyncio.run(r._retry_failed())
    assert [ref for ref, _ in writes] == ["a"] and writes[0][1]["jarvis"] == "Queued"
    assert r.pick([NS(ref="a", project="P", due="", start_after="", after="")]) == []   # waits RETRY_GAP
    r.retry_at["a"] = time.monotonic() - 1
    r.finished.clear()
    assert [t.ref for t in r.pick([NS(ref="a", project="P", due="", start_after="", after="")])] == ["a"]


def test_stopped_project_tickets_are_closed_and_never_start(monkeypatch):
    tickets = [card("q", project="Apartment Search"), card("n", project="Apartment Search", jarvis="Needs me"),
               card("f", project="Apartment Search", jarvis="Failed"), card("d", project="Apartment Search", jarvis="Done"),
               card("x", project="Apartment Search", jarvis="")]
    unqueued = []

    async def all_tickets(project):
        return tickets if project == "Apartment Search" else []

    async def unqueue(t, reason):
        unqueued.append(t.ref)
        assert "stopped" in reason

    monkeypatch.setattr(runner.board, "all_tickets", all_tickets)
    monkeypatch.setattr(runner.board, "unqueue", unqueue)
    monkeypatch.setattr(runner.board, "boards", lambda: {"Apartment Search": "", "Jarvis": ""})
    monkeypatch.setattr(runner, "project_stopped", lambda p: "found a flat" if p == "Apartment Search" else "")

    async def notify(*a):
        pass

    r = runner.Runner(notify)
    asyncio.run(r._close_stopped())
    assert unqueued == ["q", "n", "f"]
    q = [NS(ref="q", project="Apartment Search", due="", start_after="", after=""),
         NS(ref="j", project="Jarvis", due="", start_after="", after="")]
    assert [t.ref for t in r.pick(q)] == ["j"]


def test_set_project_stopped(monkeypatch, tmp_path):
    f = tmp_path / "projects.json"
    f.write_text(json.dumps({"Apartment Search": {"about": "a", "folders": []}, "Jarvis": {"about": "j", "folders": []}}))
    monkeypatch.setattr(config, "PROJECTS_FILE", f)
    monkeypatch.setattr(config, "_projects", {"mtime": 0.0, "version": 0})
    monkeypatch.setattr(config, "PROJECTS", {})
    config.set_project_stopped("Apartment Search", "2026-12-04: found a flat")
    assert config.project_stopped("Apartment Search") == "2026-12-04: found a flat"
    assert config.project_stopped("Jarvis") == ""
    assert "STOPPED" in config.projects_text().splitlines()[0]
    config.set_project_stopped("Apartment Search", None)
    assert config.project_stopped("Apartment Search") == "" and "stopped" not in json.loads(f.read_text())["Apartment Search"]


def test_stop_and_resume_project_tools(monkeypatch, tmp_path):
    from core import tools
    f = tmp_path / "projects.json"
    f.write_text(json.dumps({"Apartment Search": {"about": "a", "folders": []}}))
    monkeypatch.setattr(config, "PROJECTS_FILE", f)
    monkeypatch.setattr(config, "_projects", {"mtime": 0.0, "version": 0})
    saved = dict(config.PROJECTS)        # the tools module holds this same dict: put it back afterwards
    try:
        _tools_roundtrip(monkeypatch)
    finally:
        config.PROJECTS.clear()
        config.PROJECTS.update(saved)


def _tools_roundtrip(monkeypatch):
    from core import tools
    config.reload_projects()
    unqueued = []

    async def all_tickets(project):
        return [card("n", project="Apartment Search", jarvis="Needs me")]

    async def unqueue(t, reason):
        unqueued.append(t.ref)

    monkeypatch.setattr(runner.board, "all_tickets", all_tickets)
    monkeypatch.setattr(runner.board, "unqueue", unqueue)
    tools.hooks.runner = runner.Runner(lambda *a: None)
    srv = tools.make_server("test")
    out = str(asyncio.run(srv.call_tool("stop_project", {"project": "apartment search", "reason": "found a flat"})))
    assert "is stopped" in out and "n" in unqueued and config.project_stopped("Apartment Search").endswith("found a flat")
    out = str(asyncio.run(srv.call_tool("add_task", {"project": "Apartment Search", "task": "x", "my_words": "x"})))
    assert "resume_project" in out or "Unknown project" in out
    out = str(asyncio.run(srv.call_tool("resume_project", {"project": "Apartment Search"})))
    assert "active again" in out and config.project_stopped("Apartment Search") == ""
