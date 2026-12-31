"""Tests for reduced context token usage across Jarvis brain, memory injection, and workers."""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from core import accounts, brain as brain_mod, config, coremem, mac, memory, runner
from core.board import Ticket
from scripts import node_agent


def test_projects_text_and_coremem_caps(tmp_path, monkeypatch):
    pfile = tmp_path / "projects.json"
    long_about = "word " * 80
    pfile.write_text(json.dumps({
        "ActiveProj": {"host": "andijon", "about": long_about, "folders": ["a/b"], "board": "b1"},
        "StoppedProj": {"host": "namangan", "stopped": "done", "about": long_about, "folders": ["c/d"]},
    }))
    monkeypatch.setattr(config, "PROJECTS_FILE", pfile)
    monkeypatch.setattr(config, "_projects", {"mtime": 0.0, "version": 0})
    monkeypatch.setattr(config, "PROJECTS", {})

    txt = config.projects_text()
    lines = txt.splitlines()
    assert len(lines[0]) < 220
    assert "[andijon]" in lines[0] and "…" in lines[0]
    assert "[namangan] [STOPPED: done]" in lines[1]
    assert "word word word" not in lines[1]

    monkeypatch.setattr(coremem, "CORE", tmp_path / "CORE.md")
    monkeypatch.setattr(coremem, "STATE_FILE", tmp_path / "core_state.json")
    assert coremem.MAX_CHARS == 4500 and coremem.MAX_ENTRIES == 60
    for i in range(65):
        coremem.put(f"Entry {i} " + "x" * 350, "fact", key=f"k-{i}", date=f"2026-12-{(i % 28) + 1:02d}")
    entries = coremem.load()
    assert len(entries) <= 60
    assert len(next(iter(entries.values()))["text"]) <= 260
    assert len(coremem.text()) <= 4500


def test_memory_context_for_skips_acks_dedupes_seen_and_respects_budget(monkeypatch):
    searched = []

    async def fake_search(q, k=4):
        searched.append(q)
        return [(0.91, {"id": "m1", "ts": 1700000000.0, "kind": "chat", "thread": "th1", "text": "Deploy uses port 8227 on Namangan."})]

    monkeypatch.setattr(memory, "search", fake_search)
    monkeypatch.setattr(memory, "_load", lambda: [
        {"id": "m1", "ts": 1700000000.0, "kind": "chat", "thread": "th1", "text": "Deploy uses port 8227 on Namangan. " + "z" * 400},
        {"id": "m2", "ts": 1700000100.0, "kind": "chat", "thread": "th1", "text": "Follow-up confirmed nginx proxy. " + "y" * 400},
    ])
    monkeypatch.setattr(memory, "_threads", lambda: {"th1": {"label": "Namangan deploy", "related": []}})

    async def _run():
        # Internal prefixes and short acks skip search completely
        for skip in ("ok", "Rahmat!", "да", "[WORKER REPORT] done", "[DAILY SUMMARY] today"):
            assert await memory.context_for(skip) == ""
        assert searched == []

        seen = set()
        first = await memory.context_for("Which port is Namangan deploy on?", seen_ids=seen)
        assert "8227" in first and len(first) <= 1800
        assert seen == {"m1", "m2"}

        # Repeat question in the same live session doesn't re-inject the same items
        second = await memory.context_for("Wait, was Namangan nginx confirmed?", seen_ids=seen)
        assert second == ""

    asyncio.run(_run())


def test_brain_rotates_on_token_and_turn_limits_with_carryover(monkeypatch):
    monkeypatch.setattr(brain_mod, "JARVIS_ENGINE", "claude")
    monkeypatch.setattr(accounts, "JARVIS_ENGINE", "claude")
    monkeypatch.setattr(accounts, "active_engine", lambda default="": "claude")
    monkeypatch.setattr(brain_mod, "MAX_BRAIN_CONTEXT_TOKENS", 1000)
    monkeypatch.setattr(brain_mod, "MAX_BRAIN_TURNS", 3)
    monkeypatch.setattr(brain_mod.coremem, "text", lambda: "")
    monkeypatch.setattr(brain_mod.coremem, "version", lambda: 0)
    monkeypatch.setattr(brain_mod.memory, "log_exchange", AsyncMock())

    mem_calls = []

    async def fake_ctx(text, seen_ids=None, origin=""):
        mem_calls.append((text, set(seen_ids) if seen_ids is not None else None))
        if seen_ids is not None:
            if "item-1" in seen_ids:
                return ""
            seen_ids.add("item-1")
        return "[MEMORY]\n- item-1\n\n"

    monkeypatch.setattr(brain_mod.memory, "context_for", fake_ctx)

    started_cmds = []
    sent_payloads = []
    turn_usage = [400, 1200, 300]

    class FakeProc:
        def __init__(self, sid):
            self.pid = 123
            self.returncode = None
            self.sid = sid
            self.tok = 0
            b = self

            def _on_write(d):
                sent_payloads.append(json.loads(d))
                b.tok = turn_usage.pop(0) if turn_usage else 200

            self.stdin = type("In", (), {
                "write": lambda _self, d: _on_write(d),
                "drain": AsyncMock(),
                "close": lambda _self: setattr(b, "returncode", 0),
            })()
            self._lines = []

        @property
        def stdout(self):
            proc = self
            class Out:
                async def readline(_self):
                    if not proc._lines:
                        if proc.returncode is not None:
                            return b""
                        # Two API calls in the turn (a tool call, then the answer), like the real CLI:
                        # each "assistant" event carries that call's usage; "result" carries their SUM.
                        call1 = {"input_tokens": 50, "cache_read_input_tokens": proc.tok - 30, "output_tokens": 10}
                        call2 = {"input_tokens": 100, "cache_read_input_tokens": proc.tok, "output_tokens": 20}
                        proc._lines = [json.dumps(e).encode() + b"\n" for e in [
                            {"type": "system", "subtype": "init", "session_id": proc.sid},
                            {"type": "assistant", "message": {"usage": call1, "content": [
                                {"type": "tool_use", "name": "mcp__jarvis__add_task",
                                 "input": {"project": "Jarvis", "title": f"Fix {proc.sid}"}},
                                {"type": "tool_use", "name": "mcp__jarvis__recall", "input": {"q": "x"}},
                            ]}},
                            {"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": f"Ans-{proc.sid}"}}},
                            {"type": "assistant", "message": {"usage": call2, "content": [{"type": "text", "text": "x"}]}},
                            {
                                "type": "result",
                                "result": f"Reply {proc.sid}",
                                "is_error": False,
                                "session_id": proc.sid,
                                "usage": {k: call1[k] + call2[k] for k in call1},
                            },
                        ]]
                    return proc._lines.pop(0) if proc._lines else b""
            return Out()

        def terminate(self):
            self.returncode = 0

        async def wait(self):
            self.returncode = 0
            return 0

    procs = []

    async def fake_exec(*cmd, **kw):
        started_cmds.append(list(cmd))
        p = FakeProc(f"sess-{len(started_cmds)}")
        procs.append(p)
        return p

    monkeypatch.setattr(brain_mod.asyncio, "create_subprocess_exec", fake_exec)

    async def _run():
        b = brain_mod.Brain("chat")
        r1 = await b.reply("First question")
        assert r1 == "Ans-sess-1"
        assert "--resume" not in started_cmds[0]
        assert b.session_context_tokens == 520   # the last call's size, not the turn's sum (950)

        # Turn 2 stays in same session (520 < 1000), deduped memory
        r2 = await b.reply("Second question")
        assert r2 == "Ans-sess-1"
        assert len(started_cmds) == 1
        assert b.session_context_tokens == 1320   # exceeds MAX_BRAIN_CONTEXT_TOKENS=1000

        # Turn 3 rotates onto a fresh session without --resume, resets memory dedupe, and prepends carryover
        r3 = await b.reply("Third question")
        assert r3 == "Ans-sess-2"
        assert len(started_cmds) == 2
        assert "--resume" not in started_cmds[1]
        assert b.session_id == "sess-2"
        assert b.session_turns == 1
        assert "[RECENT CONTEXT" in sent_payloads[-1]["message"]["content"]
        assert "First question" in sent_payloads[-1]["message"]["content"]
        # The fresh session is told which tickets were already filed, so it won't file them again
        assert 'add_task({"project": "Jarvis", "title": "Fix sess-1"})' in sent_payloads[-1]["message"]["content"]
        assert "recall(" not in sent_payloads[-1]["message"]["content"]
        # Memory was allowed to re-inject after session reset
        assert len(mem_calls[2][1]) == 0

    asyncio.run(_run())


def test_workers_use_fresh_sessions_per_ticket_and_strip_mcps(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "active_engine", lambda default="": "claude")
    monkeypatch.setattr(runner, "JARVIS_ENGINE", "claude")
    monkeypatch.setattr(runner, "project_dirs", lambda p: [tmp_path])
    monkeypatch.setattr(runner, "SHOTS", tmp_path)
    monkeypatch.setattr(runner, "LOGS", tmp_path)
    monkeypatch.setattr(runner, "SESSIONS", tmp_path / "sessions.json")
    monkeypatch.setattr(runner, "WORKER_SETTINGS", '{"hooks":{}}')
    monkeypatch.setattr(runner.board, "update", AsyncMock(return_value=True))
    monkeypatch.setattr(runner.board, "append_log", AsyncMock())
    monkeypatch.setattr(runner.gitsync, "auto_ensure_project", AsyncMock())
    monkeypatch.setattr(runner.gitsync, "auto_sync_project", AsyncMock())

    cmds = []

    class DoneProc:
        def __init__(self, out, sid):
            self.pid = 400 + len(cmds)
            self.returncode = 0
            out.write(b"".join(json.dumps(e).encode() + b"\n" for e in [
                {"type": "system", "subtype": "init", "session_id": sid},
                {"type": "result", "result": "Done.", "is_error": False, "session_id": sid},
            ]))

        async def wait(self):
            return 0

    async def fake_exec(*cmd, **kw):
        cmds.append(list(cmd))
        return DoneProc(kw["stdout"], f"w-sess-{len(cmds)}")

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", fake_exec)

    r = runner.Runner(AsyncMock())
    c1 = Ticket(page_id="local:t1", ref="t-1", project="SameProj", title="First", status="", jarvis="Queued", note="", sprint="", url="")
    c2 = Ticket(page_id="local:t2", ref="t-2", project="SameProj", title="Second", status="", jarvis="Queued", note="", sprint="", url="")

    asyncio.run(r._work(c1))
    asyncio.run(r._work(c2))

    assert len(cmds) == 2
    for cmd in cmds:
        assert "--resume" not in cmd
        assert "--strict-mcp-config" in cmd
        assert cmd[cmd.index("--setting-sources") + 1] == ""
        assert "--settings" in cmd

    # Sessions file cleaned up after Done
    saved = json.loads((tmp_path / "sessions.json").read_text()) if (tmp_path / "sessions.json").exists() else {}
    assert saved == {}

    # Remote Claude worker command also strips user MCPs/plugins
    monkeypatch.setattr(node_agent, "LOGS", tmp_path / "rlogs")
    monkeypatch.setattr(node_agent, "SHOTS", tmp_path / "rshots")
    monkeypatch.setattr(node_agent, "REMOTE_WORKERS", tmp_path / "rworkers.json")
    monkeypatch.setattr(accounts, "claude_cli", lambda: "/usr/bin/claude")
    remote_cmds = []

    class FakePopen:
        pid = 999

    monkeypatch.setattr(node_agent.subprocess, "Popen", lambda cmd, **kw: remote_cmds.append(cmd) or FakePopen())
    res = node_agent.worker_start({"project": "SameProj", "ref": "t-3", "cwd": str(tmp_path), "prompt": "hi", "engine": "claude"})
    assert res["ok"] is True
    assert "--strict-mcp-config" in remote_cmds[0]
    assert remote_cmds[0][remote_cmds[0].index("--setting-sources") + 1] == ""


def test_mac_worker_strips_mcps_and_rotates_stale_session(tmp_path, monkeypatch):
    for name in ("LOGS", "SHOTS", "WORKDIR"):
        monkeypatch.setattr(mac, name, tmp_path)
    monkeypatch.setattr(mac, "SESSION", tmp_path / "mac_session.json")
    monkeypatch.setattr(accounts, "active_engine", lambda default="": "claude")
    monkeypatch.setattr(mac, "MAC_SESSION_MAX_USES", 2)

    cmds = []

    class FakeProc:
        def __init__(self, sid):
            self.lines = [
                json.dumps({"type": "system", "subtype": "init", "session_id": sid}).encode() + b"\n",
                json.dumps({"type": "result", "result": "Done.", "is_error": False, "session_id": sid}).encode() + b"\n",
                b"",
            ]
            self.returncode = 0
            self.stdout = self

        async def readline(self):
            return self.lines.pop(0)

        async def wait(self):
            return 0

    async def exec_(*cmd, **kw):
        cmds.append(list(cmd))
        return FakeProc("mac-s1" if len(cmds) < 3 else "mac-s2")

    monkeypatch.setattr(mac.asyncio, "create_subprocess_exec", exec_)

    mw = mac.MacWorker()
    asyncio.run(mw.run("task 1", "one"))
    asyncio.run(mw.run("task 2", "two"))
    asyncio.run(mw.run("task 3", "three"))

    assert "--strict-mcp-config" in cmds[0]
    assert cmds[0][cmds[0].index("--setting-sources") + 1] == ""
    assert "--resume" not in cmds[0]
    assert "--resume" in cmds[1]       # immediate follow-up ("now close it") resumes
    assert "--resume" not in cmds[2]   # rotated once uses hit MAC_SESSION_MAX_USES=2


def test_app_chat_brain_passes_its_origin_to_memory(monkeypatch):
    """An app chat's brain reads memory for its own chat only and tags what it stores (ticket 3323a0a7)."""
    ctx_kw, log_kw = {}, {}

    async def fake_ctx(text, seen_ids=None, origin=""):
        ctx_kw["origin"] = origin
        return ""

    async def fake_log(channel, said, reply, source=""):
        log_kw["source"] = source

    async def fake_ask(self, text, on_step=None, by_sanjar=None):
        yield "answer"

    monkeypatch.setattr(brain_mod.memory, "context_for", fake_ctx)
    monkeypatch.setattr(brain_mod.memory, "log_exchange", fake_log)
    monkeypatch.setattr(brain_mod.Brain, "_ask", fake_ask)

    async def _run():
        b = brain_mod.Brain("chat")
        b.origin = "app:x"
        assert await b.reply("is it done?") == "answer"
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    asyncio.run(_run())
    assert ctx_kw == {"origin": "app:x"}
    assert log_kw == {"source": "app:x"}
