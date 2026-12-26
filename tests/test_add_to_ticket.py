"""Ticket 17b03909: in one app chat Jarvis filed f307afee for "notifications stay unread", and when Sanjar
clarified ("I'm opening it in the chat itself") it filed 13b96639 for the same bug. Root cause: Jarvis had no way
to add his words to a ticket already filed (queue_ticket refuses a Queued/Working one, answer_task only takes a
"Needs me" answer), so add_task was its only move. Now add_to_ticket adds them to the ticket, and a running
worker gets them in its own session when its turn ends."""
import asyncio
import sys
from types import SimpleNamespace as NS

import pytest

from core import board, config, localboard, origin, runner, tools
from core.board import Ticket

WORKER = """
import json, os, sys, time
def out(e):
    sys.stdout.write(json.dumps(e) + "\\n"); sys.stdout.flush()
out({"type": "system", "subtype": "init", "session_id": "s-1"})
if "--resume" in sys.argv:
    prompt = sys.argv[sys.argv.index("-p") + 1]
    out({"type": "result", "result": "Redone for the chat view. PROMPT:" + prompt, "is_error": False})
else:
    open(os.environ["MARK"], "w").write("started")
    time.sleep(1.5)        # Sanjar clarifies while it works
    out({"type": "result", "result": "Fixed the Updates badge.", "is_error": False})
"""


def run_worker(monkeypatch, tmp_path, during):
    script = tmp_path / "fake_claude.py"
    script.write_text(WORKER)
    mark = tmp_path / "mark"
    real_exec = asyncio.create_subprocess_exec
    told, cmds = [], []

    async def exec_(*cmd, **kw):
        cmds.append(cmd)
        env = {**kw.pop("env", {}), "MARK": str(mark)}
        return await real_exec(sys.executable, str(script), *cmd[1:], env=env, **kw)

    async def nothing(*a, **kw):
        pass

    async def notify(c, kind, text, photos):
        told.append((kind, text))

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", exec_)
    monkeypatch.setattr(runner.board, "update", nothing)
    monkeypatch.setattr(runner.board, "append_log", nothing)
    monkeypatch.setattr(runner.gitsync, "auto_sync_project", nothing)
    monkeypatch.setattr(runner.gitsync, "auto_ensure_project", nothing)
    monkeypatch.setattr(runner, "project_dirs", lambda p: [tmp_path])
    monkeypatch.setattr(runner.accounts, "active_engine", lambda default="": "claude")
    monkeypatch.setattr(runner, "SHOTS", tmp_path)
    monkeypatch.setattr(runner, "LOGS", tmp_path)
    monkeypatch.setattr(runner, "SESSIONS", tmp_path / "sessions.json")
    card = Ticket(page_id="p-1", ref="f307afee", project="Jarvis App", title="Updates badge", status="",
                  jarvis="Queued", note="", sprint="", url="u")

    async def go():
        work = asyncio.create_task(runner.Runner(notify)._work(card))
        while not mark.exists():
            await asyncio.sleep(0.05)
        during()
        await asyncio.wait_for(work, 20)

    asyncio.run(go())
    return told, cmds


def test_running_worker_gets_his_clarification_in_the_same_session(monkeypatch, tmp_path):
    runner.add_to_ticket("f307afee", "stale words from an earlier run")      # a fresh start drops these
    told, cmds = run_worker(monkeypatch, tmp_path, lambda: runner.add_to_ticket(
        "f307afee", "Sanjar added (the app): I'm opening it in the chat itself, not from Updates"))
    assert len(cmds) == 2 and "--resume" in cmds[1] and cmds[1][cmds[1].index("--resume") + 1] == "s-1"
    assert len(told) == 1 and told[0][0] == "done"
    assert "I'm opening it in the chat itself" in told[0][1] and "stale words" not in told[0][1]
    assert runner.take_added("f307afee") == []


def test_without_additions_the_worker_finishes_once(monkeypatch, tmp_path):
    told, cmds = run_worker(monkeypatch, tmp_path, lambda: None)
    assert len(cmds) == 1 and told == [("done", "Fixed the Updates badge.")]


@pytest.fixture
def jarvis_board(monkeypatch, tmp_path):
    monkeypatch.setattr(localboard, "_ready", set())
    monkeypatch.setitem(config.PROJECTS, "Jarvis App", {"folders": [], "local": True})
    monkeypatch.setattr(board, "boards", lambda: {"Jarvis App": "local"})
    monkeypatch.setattr(origin, "FILE", tmp_path / "ticket_origin.json")
    monkeypatch.setattr(tools, "project_stopped", lambda p: "")
    tools.hooks.runner = NS(current={})
    return tools.make_server("Telegram")


def call(server, **args):
    res = asyncio.run(server.call_tool("add_to_ticket", {"project": "Jarvis App", **args}))
    return str(res)


def test_queued_ticket_gets_his_words_in_its_log(jarvis_board):
    t = localboard.add_ticket("Jarvis App", "Updates badge stays", "badge stays")
    out = call(jarvis_board, ticket=t.ref, request="I open it in the chat itself")
    assert "will read it when it starts" in out
    assert localboard.body_lines(t.page_id)[-1] == "Sanjar added (Telegram): I open it in the chat itself"
    assert localboard.get(t.ref).jarvis == "Queued" and len(localboard.tickets("Jarvis App")) == 1


def test_working_ticket_goes_to_its_running_worker(jarvis_board):
    t = localboard.add_ticket("Jarvis App", "Updates badge stays", "")
    localboard.set_fields(t.ref, jarvis="Working")
    out = call(jarvis_board, ticket="badge stays", request="in the chat itself", assumptions="not from Updates")
    assert "gets it when its current turn ends" in out
    assert runner.take_added(t.ref) == ["Sanjar added (Telegram): in the chat itself\n"
                                        "Assumed by Jarvis, NOT said by Sanjar: not from Updates"]
    assert localboard.get(t.ref).jarvis == "Working"


@pytest.mark.parametrize("state", ["Done", "Needs me", "Failed"])
def test_finished_or_waiting_ticket_is_queued_again(jarvis_board, state):
    t = localboard.add_ticket("Jarvis App", "Updates badge stays", "")
    localboard.set_fields(t.ref, jarvis=state)
    out = call(jarvis_board, ticket=t.ref, request="still unread in the chat")
    assert "queued it again" in out and localboard.get(t.ref).jarvis == "Queued"
    assert runner.take_added(t.ref) == []


def test_unknown_ticket_says_so(jarvis_board):
    assert "0 tickets match" in call(jarvis_board, ticket="nothing like it", request="x")
