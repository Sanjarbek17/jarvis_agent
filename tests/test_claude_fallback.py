"""Tests for falling back to Claude when all Antigravity accounts hit quota, cluster sync, and switching back."""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from starlette.testclient import TestClient

from core import accounts, autoanswer, brain as brain_mod, cluster, expenses, mac as mac_mod, logmask, memory, runner, usagewatch
from core.board import Ticket
from scripts import node_agent


def _cred(email: str, tag: str = "tok1", expiry: str = "2026-12-03T16:00:00Z") -> dict:
    return {
        "token": {
            "access_token": f"SECRET_ACCESS_{tag}_{email}",
            "refresh_token": f"SECRET_REFRESH_{tag}_{email}",
            "token_type": "Bearer",
            "expiry": expiry,
        },
        "auth_method": "consumer",
        "id_token_email": email,
        "writer_id": f"SECRET_WRITER_{email}",
    }


def _seed_store(monkeypatch, emails: list[str], *, claude_bin: str = "/usr/local/bin/claude"):
    os_holder = {"cred": _cred(emails[0], tag="init")}
    monkeypatch.setattr(accounts, "read_os_credential", lambda: os_holder["cred"])
    monkeypatch.setattr(accounts, "write_os_credential", lambda p: os_holder.update({"cred": p}) or True)
    monkeypatch.setattr(accounts, "NODE_NAME", "mac")
    monkeypatch.setattr(accounts, "JARVIS_ENGINE", "antigravity")
    monkeypatch.setattr(accounts, "claude_cli", lambda: claude_bin)

    now = time.time()
    store = {
        "active_email": emails[0],
        "switched_at": now - 10,
        "switched_by": "mac",
        "fallback_engine": "",
        "fallback_at": 0.0,
        "fallback_until": 0.0,
        "fallback_by": "",
        "fallback_reason": "",
        "accounts": {
            e: {
                "email": e,
                "payload": _cred(e, tag="init"),
                "added_at": now - 100,
                "updated_at": now - 10,
                "limited_until": 0.0,
                "limit_set_at": 0.0,
                "limit_reason": "",
                "quota_5h_remaining": None,
                "quota_5h_resets_at": 0.0,
                "quota_weekly_remaining": None,
                "quota_weekly_resets_at": 0.0,
                "quota_checked_at": 0.0,
            }
            for e in emails
        },
    }
    accounts.save_store(store)
    accounts.save_applied(emails[0], now - 10)
    return os_holder


def test_all_accounts_limited_activates_claude_fallback_and_syncs(monkeypatch):
    os_holder = _seed_store(monkeypatch, ["a@gmail.com", "b@gmail.com"])
    pushed = []

    async def fake_push():
        pushed.append(accounts.load_store())
        return ["andijon", "namangan"]

    monkeypatch.setattr(cluster, "push_accounts_to_peers", fake_push)
    monkeypatch.setattr(accounts, "NODE_NAME", "mac")   # synced_nodes starts with the node that switched
    now = time.time()

    async def all_empty(timeout=20.0):
        return {"gemini_5h": {"remaining": 0.0, "utilization": 1.0, "resets_at": now + 1800, "status": "rejected"}}

    monkeypatch.setattr(accounts, "probe_current_quota", all_empty)
    g0 = accounts.generation()

    res = asyncio.run(accounts.handle_usage_limit("a@gmail.com", resets_at=now + 2400, reason="worker_quota"))
    assert res.switched is False
    assert res.reason == "all_accounts_limited"
    assert res.fallback_engine == "claude"
    assert res.fallback_activated is True
    assert res.synced_nodes == ["mac", "andijon", "namangan"]
    assert abs(res.earliest_reset - (now + 1800)) < 5
    assert os_holder["cred"]["id_token_email"] == "a@gmail.com"
    assert accounts.generation() > g0
    assert accounts.active_engine("antigravity") == "claude"
    assert accounts.is_claude_fallback("antigravity") is True
    assert "Claude fallback" in accounts.status_text()
    assert len(pushed) == 1 and pushed[0]["fallback_engine"] == "claude"

    # Second concurrent limit hit stays in fallback without re-activating
    res2 = asyncio.run(accounts.handle_usage_limit("b@gmail.com", resets_at=now + 1800, reason="worker_quota"))
    assert res2.fallback_engine == "claude"
    assert res2.fallback_activated is False

    # Disabled via env var: no fallback
    monkeypatch.setenv("JARVIS_CLAUDE_FALLBACK", "0")
    st = accounts.load_store()
    st["fallback_engine"] = ""
    accounts.save_store(st)
    res3 = asyncio.run(accounts.handle_usage_limit("a@gmail.com", resets_at=now + 1800))
    assert res3.fallback_engine == ""
    assert accounts.active_engine("antigravity") == "antigravity"


def test_cluster_sync_propagates_and_clears_claude_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
    monkeypatch.setattr(node_agent, "supervisor_tick", AsyncMock(return_value="off"))   # never asks the real nodes
    and_state = tmp_path / "andijon" / "state"
    and_state.mkdir(parents=True)
    and_tok = tmp_path / "andijon" / "antigravity-oauth-token"

    monkeypatch.setattr(cluster, "STATE", and_state)
    monkeypatch.setattr(cluster, "LEASE_FILE", and_state / "cluster_lease.json")
    monkeypatch.setattr(cluster, "LOCAL_FILE", and_state / "cluster_local.json")
    monkeypatch.setattr(cluster, "NODE_NAME", "andijon")
    monkeypatch.setattr(node_agent, "STATE", and_state)
    monkeypatch.setattr(accounts, "ACCOUNTS_FILE", and_state / "agy_accounts.json")
    monkeypatch.setattr(accounts, "APPLIED_FILE", and_state / "agy_applied.json")
    monkeypatch.setattr(accounts, "LINUX_TOKEN_PATHS", [and_tok])
    monkeypatch.setattr(accounts, "IS_MAC", False)
    monkeypatch.setattr(accounts, "NODE_NAME", "andijon")
    monkeypatch.setattr(accounts, "JARVIS_ENGINE", "antigravity")
    monkeypatch.setattr(accounts, "read_os_credential", lambda: json.loads(and_tok.read_text()) if and_tok.exists() else None)
    monkeypatch.setattr(accounts, "write_os_credential", lambda p: and_tok.write_text(json.dumps(p)) or True)
    and_tok.write_text(json.dumps(_cred("a@gmail.com", tag="and")))

    ops = node_agent.ClusterOps(
        node_name="andijon",
        started_at=1000.0,
        now=lambda: 1100.0,
        is_jarvis_running=lambda: False,
        check_internet=AsyncMock(return_value=True),
    )
    app = node_agent.build_app(ops)
    headers = {"Authorization": "Bearer cluster-tok"}

    with TestClient(app) as client:
        mac_fb_store = {
            "active_email": "a@gmail.com",
            "switched_at": 1500.0,
            "switched_by": "mac",
            "fallback_engine": "claude",
            "fallback_at": 2000.0,
            "fallback_until": 3600.0,
            "fallback_by": "mac",
            "fallback_reason": "brain_quota",
            "accounts": {
                "a@gmail.com": {"email": "a@gmail.com", "payload": _cred("a@gmail.com"), "updated_at": 1500.0, "limited_until": 3600.0, "limit_set_at": 2000.0},
                "b@gmail.com": {"email": "b@gmail.com", "payload": _cred("b@gmail.com"), "updated_at": 1500.0, "limited_until": 3800.0, "limit_set_at": 2000.0},
            },
        }
        g0 = accounts.generation()
        r1 = client.post("/cluster/account", json={"store": mac_fb_store}, headers=headers)
        assert r1.status_code == 200
        assert r1.json()["fallback_engine"] == "claude"
        assert accounts.is_claude_fallback("antigravity") is True
        assert accounts.generation() > g0

        # Clearing fallback with a newer timestamp switches standby back to antigravity
        g1 = accounts.generation()
        mac_reset_store = {
            **mac_fb_store,
            "fallback_engine": "",
            "fallback_at": 3700.0,
            "fallback_until": 0.0,
            "fallback_reason": "",
        }
        r2 = client.post("/cluster/account", json={"store": mac_reset_store}, headers=headers)
        assert r2.status_code == 200
        assert r2.json()["fallback_engine"] == ""
        assert accounts.is_claude_fallback("antigravity") is False
        assert accounts.generation() > g1

        # Stale fallback snapshot cannot re-enable fallback
        r3 = client.post("/cluster/account", json={"store": mac_fb_store}, headers=headers)
        assert r3.status_code == 200
        assert accounts.is_claude_fallback("antigravity") is False


def test_brain_falls_back_to_claude_and_switches_back_on_reset(monkeypatch):
    _seed_store(monkeypatch, ["a@gmail.com", "b@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=["andijon", "namangan"]))
    monkeypatch.setattr(brain_mod, "JARVIS_ENGINE", "antigravity")
    monkeypatch.setattr(brain_mod.memory, "context_for", AsyncMock(return_value=""))
    monkeypatch.setattr(brain_mod.memory, "log_exchange", AsyncMock())

    now = time.time()

    async def all_empty(timeout=20.0):
        return {"gemini_5h": {"remaining": 0.0, "utilization": 1.0, "resets_at": now + 1800, "status": "rejected"}}

    monkeypatch.setattr(accounts, "probe_current_quota", all_empty)
    notes = []

    async def sender(msg):
        notes.append(msg)

    monkeypatch.setattr(brain_mod.usagewatch, "sender", sender)

    started_cmds = []

    class FakeStdin:
        def write(self, data):
            pass

        async def drain(self):
            pass

        def close(self):
            pass

    class FakeStdout:
        def __init__(self, lines):
            self._lines = list(lines)

        async def readline(self):
            return self._lines.pop(0) if self._lines else b""

    class FakeProc:
        def __init__(self, lines):
            self.pid = 200 + len(started_cmds)
            self.returncode = None
            self.stdin = FakeStdin()
            self.stdout = FakeStdout(lines)

        def terminate(self):
            self.returncode = 0

        async def wait(self):
            self.returncode = 0
            return 0

    phase = {"step": 0}

    async def fake_exec(*cmd, **kw):
        started_cmds.append(cmd)
        if cmd[0] != "claude":
            if phase["step"] == 0:
                phase["step"] = 1
                return FakeProc([
                    json.dumps({"event": "init", "conversation_id": "agy-conv-1"}).encode() + b"\n",
                    json.dumps({"event": "result", "result": {"status": "ERROR", "error": "RESOURCE_EXHAUSTED"}}).encode() + b"\n",
                ])
            return FakeProc([
                json.dumps({"event": "step_update", "step_update": {"text_delta": "Back on Antigravity.", "conversation_id": "agy-conv-1"}}).encode() + b"\n",
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "conversation_id": "agy-conv-1"}}).encode() + b"\n",
            ])
        return FakeProc([
            json.dumps({"type": "system", "subtype": "init", "session_id": "claude-sess-1"}).encode() + b"\n",
            json.dumps({"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "Answered on Claude."}}, "session_id": "claude-sess-1"}).encode() + b"\n",
            json.dumps({"type": "result", "result": "Answered on Claude.", "is_error": False, "session_id": "claude-sess-1"}).encode() + b"\n",
        ])

    monkeypatch.setattr(brain_mod.asyncio, "create_subprocess_exec", fake_exec)

    b = brain_mod.Brain("chat")
    reply1 = asyncio.run(b.reply("hello"))
    assert reply1 == "Answered on Claude."
    assert started_cmds[0][0] == brain_mod.AGY_CLI
    assert started_cmds[1][0] == "claude"
    # Antigravity conversation ID must NOT leak into Claude --resume
    assert "--resume" not in started_cmds[1]
    assert any("falling back to Claude" in n and "andijon, namangan" in n for n in notes)

    # Simulate an Antigravity account's cooldown expiring
    st = accounts.load_store()
    st["accounts"]["b@gmail.com"]["limited_until"] = time.time() - 5
    accounts.save_store(st)

    async def b_healthy(timeout=20.0):
        return {"gemini_5h": {"remaining": 0.95, "utilization": 0.05, "resets_at": time.time() + 18000, "status": "allowed"}}

    monkeypatch.setattr(accounts, "probe_current_quota", b_healthy)
    sw = asyncio.run(accounts.check_available_after_limit())
    assert sw is not None and sw.switched is True and sw.returned_from_fallback is True
    assert sw.new_email == "b@gmail.com"
    assert accounts.is_claude_fallback("antigravity") is False

    reply2 = asyncio.run(b.reply("status now?"))
    assert reply2 == "Back on Antigravity."
    assert started_cmds[2][0] == brain_mod.AGY_CLI
    # Restores Antigravity's own conversation id, NOT Claude's session id
    assert "--conversation" in started_cmds[2]
    assert started_cmds[2][started_cmds[2].index("--conversation") + 1] == "agy-conv-1"


def test_runner_worker_falls_back_to_claude_and_tick_switches_back(tmp_path, monkeypatch):
    _seed_store(monkeypatch, ["a@gmail.com", "b@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=["andijon"]))
    monkeypatch.setattr(runner, "JARVIS_ENGINE", "antigravity")

    now = time.time()

    async def all_empty(timeout=20.0):
        return {"gemini_5h": {"remaining": 0.0, "utilization": 1.0, "resets_at": now + 1800, "status": "rejected"}}

    monkeypatch.setattr(accounts, "probe_current_quota", all_empty)

    notes, writes, cmds = [], [], []

    async def note(t):
        notes.append(t)

    async def update(t, **kw):
        writes.append(kw)

    async def append_log(pid, lines):
        pass

    class Proc:
        def __init__(self, events, out):
            out.write(b"".join(json.dumps(e).encode() + b"\n" for e in events))
            self.returncode, self.pid = 0, 1

        async def wait(self):
            return self.returncode

    async def exec_(*cmd, **kw):
        cmd = logmask.unwrap(cmd)       # the worker runs through the log-masking pipe
        cmds.append(cmd)
        if cmd[0] != "claude":
            events = [
                {"event": "init", "conversation_id": "agy-w1"},
                {"event": "result", "result": {"status": "ERROR", "error": "RESOURCE_EXHAUSTED"}},
            ]
        else:
            events = [
                {"type": "system", "subtype": "init", "session_id": "claude-w1"},
                {"type": "result", "result": "Finished on Claude.", "is_error": False, "session_id": "claude-w1"},
            ]
        return Proc(events, kw["stdout"])

    monkeypatch.setattr(runner.usagewatch, "sender", note)
    monkeypatch.setattr(runner.board, "update", update)
    monkeypatch.setattr(runner.board, "append_log", append_log)
    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", exec_)
    monkeypatch.setattr(runner, "project_dirs", lambda p: [tmp_path])
    monkeypatch.setattr(runner, "SHOTS", tmp_path)
    monkeypatch.setattr(runner, "LOGS", tmp_path)
    monkeypatch.setattr(runner, "SESSIONS", tmp_path / "sessions.json")

    card = Ticket(page_id="p1", ref="t-1", project="Jarvis", title="test", status="", jarvis="Queued", note="", sprint="", url="u")
    r = runner.Runner(AsyncMock())
    asyncio.run(r._work(card))

    assert len(cmds) == 2
    assert cmds[0][0] == runner.AGY_CLI
    assert cmds[1][0] == "claude"
    assert "--resume" not in cmds[1]
    assert writes[-1]["jarvis"] == "Done"
    assert any("falling back to Claude" in n for n in notes)
    assert accounts.is_claude_fallback("antigravity") is True
    assert r.snapshot()["active_engine"] == "claude"

    # Now simulate Claude ALSO hitting 5-hour limit, then Antigravity account `a@gmail.com` resetting
    st = accounts.load_store()
    st["accounts"]["a@gmail.com"]["limited_until"] = time.time() - 5
    accounts.save_store(st)
    runner.USAGE_LIMIT.write_text(json.dumps({"until": time.time() + 3600, "refs": ["t-2"], "engine": "Claude"}))

    async def a_healthy(timeout=20.0):
        return {"gemini_5h": {"remaining": 1.0, "utilization": 0.0, "resets_at": time.time() + 18000, "status": "allowed"}}

    monkeypatch.setattr(accounts, "probe_current_quota", a_healthy)
    monkeypatch.setattr(runner.board, "queued", AsyncMock(return_value=[NS(ref="t-2", project="Jarvis", due="")]))
    started_refs = []

    async def go_tick():
        async def fake_work(t, adopt=None):
            started_refs.append(t.ref)

        r._work = fake_work
        await r._tick()
        await asyncio.sleep(0)

    asyncio.run(go_tick())
    assert started_refs == ["t-2"]
    assert accounts.is_claude_fallback("antigravity") is False
    assert accounts.active_email() == "a@gmail.com"
    assert any("switching back from Claude to Antigravity" in n for n in notes)
    assert "until" not in json.loads(runner.USAGE_LIMIT.read_text())


def test_early_probe_does_not_clear_fallback_when_probe_returns_none(monkeypatch):
    _seed_store(monkeypatch, ["a@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=[]))
    now = time.time()

    st = accounts.load_store()
    st["fallback_engine"] = "claude"
    st["fallback_at"] = now - 60
    st["fallback_until"] = now + 3600
    st["accounts"]["a@gmail.com"]["limited_until"] = now + 3600
    accounts.save_store(st)

    monkeypatch.setattr(accounts, "probe_current_quota", AsyncMock(return_value=None))
    res = asyncio.run(accounts.check_available_after_limit(probe_early=True))
    assert res is None
    assert accounts.is_claude_fallback("antigravity") is True

    # When probe returns healthy quota early, fallback clears
    monkeypatch.setattr(
        accounts,
        "probe_current_quota",
        AsyncMock(return_value={"gemini_5h": {"remaining": 0.9, "utilization": 0.1, "resets_at": now + 18000, "status": "allowed"}}),
    )
    res2 = asyncio.run(accounts.check_available_after_limit(probe_early=True))
    assert res2 is not None and res2.switched is True and res2.returned_from_fallback is True
    assert accounts.is_claude_fallback("antigravity") is False


def test_mac_worker_and_node_agent_and_helpers_fall_back_to_claude(tmp_path, monkeypatch):
    _seed_store(monkeypatch, ["a@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=[]))
    monkeypatch.setattr(accounts, "probe_current_quota", AsyncMock(return_value={
        "gemini_5h": {"remaining": 0.0, "utilization": 1.0, "resets_at": time.time() + 1800, "status": "rejected"}
    }))

    # 1. MacWorker hits quota on agy -> falls back to claude and completes
    for name in ("LOGS", "SHOTS", "WORKDIR"):
        monkeypatch.setattr(mac_mod, name, tmp_path)
    monkeypatch.setattr(mac_mod, "SESSION", tmp_path / "mac_session.json")
    monkeypatch.setattr(mac_mod, "JARVIS_ENGINE", "antigravity")

    mac_cmds = []

    class MacProc:
        def __init__(self, lines):
            self._lines = list(lines)
            self.returncode = 0
            self.stdout = self

        async def readline(self):
            return self._lines.pop(0) if self._lines else b""

        async def wait(self):
            return 0

    async def mac_exec(*cmd, **kw):
        mac_cmds.append(cmd)
        if cmd[0] != "claude":
            return MacProc([
                json.dumps({"event": "init", "conversation_id": "agy-m1"}).encode() + b"\n",
                json.dumps({"event": "result", "result": {"status": "ERROR", "error": "RESOURCE_EXHAUSTED"}}).encode() + b"\n",
                b"",
            ])
        return MacProc([
            json.dumps({"type": "result", "result": "Done on Claude.", "is_error": False, "session_id": "cl-m1"}).encode() + b"\n",
            b"",
        ])

    monkeypatch.setattr(mac_mod.asyncio, "create_subprocess_exec", mac_exec)
    txt, _, _ = asyncio.run(mac_mod.MacWorker().run("check app", "check it"))
    assert txt == "Done on Claude."
    assert mac_cmds[0][0] == mac_mod.AGY_CLI and mac_cmds[1][0] == "claude"
    assert "--resume" not in mac_cmds[1]

    # 2. Reset fallback, then test node_agent falling back from agy -> claude
    st = accounts.load_store()
    st["fallback_engine"] = ""
    st["accounts"]["a@gmail.com"]["limited_until"] = 0.0
    accounts.save_store(st)
    monkeypatch.setattr(node_agent, "collect_telemetry", AsyncMock(return_value={"node": "andijon"}))
    monkeypatch.setattr(node_agent, "_find_cli_binary", lambda: ("agy", "/usr/bin/agy"))

    na_cmds = []

    class NaProc:
        def __init__(self, rc, payload):
            self.pid = 77
            self.returncode = rc
            self._out = json.dumps(payload).encode()

        async def communicate(self):
            return self._out, b""

    async def na_exec(*cmd, **kw):
        na_cmds.append(cmd)
        if cmd[0] == "/usr/bin/agy":
            return NaProc(1, {"status": "ERROR", "error": "MODEL_CAPACITY_EXHAUSTED"})
        return NaProc(0, {"result": "andijon via claude", "is_error": False})

    monkeypatch.setattr(node_agent.asyncio, "create_subprocess_exec", na_exec)
    na_res = asyncio.run(node_agent.answer_question("status?"))
    assert na_res["ok"] is True and na_res["answer"] == "andijon via claude"
    assert na_cmds[0][0] == "/usr/bin/agy" and na_cmds[1][0] == "/usr/local/bin/claude"

    # Subsequent node_agent call while already in fallback goes straight to claude
    na_cmds.clear()
    na_res2 = asyncio.run(node_agent.answer_question("disk?"))
    assert na_res2["ok"] is True and len(na_cmds) == 1 and na_cmds[0][0] == "/usr/local/bin/claude"

    # 3. autoanswer, expenses, memory use claude directly while in fallback
    monkeypatch.setattr(autoanswer, "JARVIS_ENGINE", "antigravity")
    monkeypatch.setattr(expenses, "JARVIS_ENGINE", "antigravity")
    monkeypatch.setattr(memory, "JARVIS_ENGINE", "antigravity")
    monkeypatch.setattr(autoanswer.memory, "recall_text", AsyncMock(return_value=""))

    helper_cmds = []

    async def helper_exec(*cmd, **kw):
        helper_cmds.append(cmd[0])
        return NaProc(0, {"result": json.dumps({
            "answer": "go ahead", "basis": "your call", "needs_sanjar": False, "ask_sanjar": "",
            "check": True, "total_som": 15000, "what": "tea",
            "thread": "t1", "label": "tea", "related": [],
        }), "is_error": False})

    monkeypatch.setattr(asyncio, "create_subprocess_exec", helper_exec)
    aa = asyncio.run(autoanswer.answer(NS(project="Jarvis", ref="x", title="t", url="u"), "q?", "r"))
    assert aa and aa["answer"] == "go ahead"
    ex = asyncio.run(expenses.ask_model(tmp_path / "check.jpg"))
    assert ex["total_som"] == 15000
    mem = asyncio.run(memory._ask_claude_json("topic"))
    assert mem["thread"] == "t1"
    assert helper_cmds == ["claude", "claude", "claude"]


def test_usagewatch_reports_claude_during_fallback_without_gemini_clobber(monkeypatch):
    _seed_store(monkeypatch, ["a@gmail.com"])
    monkeypatch.setattr(usagewatch, "JARVIS_ENGINE", "antigravity")
    st = accounts.load_store()
    st["fallback_engine"] = "claude"
    st["fallback_at"] = time.time()
    accounts.save_store(st)

    now = time.time()
    # Observe Claude limit during fallback
    usagewatch.observe({"status": "allowed", "rateLimitType": "five_hour", "resetsAt": now + 7200, "utilization": 0.35})
    assert "Claude 5-hour usage: 35%" in usagewatch.status_line()

    # Gemini quota refresh during fallback must NOT emit pause note or overwrite Claude engine/window
    notes = usagewatch.observe_gemini({
        "gemini_5h": {"utilization": 1.0, "remaining": 0.0, "resets_at": now + 1800, "status": "rejected"}
    })
    assert notes == []
    stat = usagewatch.current_status()
    assert stat["engine"] == "claude"
    assert stat["fallback"] is True
    assert "claude" in stat and "gemini" in stat
    assert usagewatch.limit_summary().startswith("Claude 5h: 35% used")
