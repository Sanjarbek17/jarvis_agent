"""Tests for chat slash commands switching engine (Claude/Antigravity) and Antigravity account across nodes."""
import asyncio
import json
import py_compile
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.testclient import TestClient

from core import accounts, appserver, brain as brain_mod, chatcmd, cluster, runner, tgfmt, tools, usagewatch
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


def _seed_store(monkeypatch, emails: list[str], *, claude_bin: str = "/usr/local/bin/claude", agy_bin: str = "/usr/bin/agy"):
    os_holder = {"cred": _cred(emails[0], tag="init") if emails else None}
    monkeypatch.setattr(accounts, "read_os_credential", lambda: os_holder["cred"])
    monkeypatch.setattr(accounts, "write_os_credential", lambda p: os_holder.update({"cred": p}) or True)
    monkeypatch.setattr(accounts, "NODE_NAME", "mac")
    monkeypatch.setattr(accounts, "JARVIS_ENGINE", "antigravity")
    monkeypatch.setattr(accounts, "AGY_CLI", agy_bin)
    monkeypatch.setattr(accounts, "claude_cli", lambda: claude_bin)

    now = time.time()
    store = {
        "active_email": emails[0] if emails else "",
        "switched_at": now - 10 if emails else 0.0,
        "switched_by": "mac" if emails else "",
        "preferred_engine": "",
        "engine_at": 0.0,
        "engine_by": "",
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
                "quota_5h_remaining": 0.9 if i == 0 else 0.7,
                "quota_5h_resets_at": now + 3600,
                "quota_weekly_remaining": 0.8,
                "quota_weekly_resets_at": now + 86400,
                "quota_checked_at": now - 5,
            }
            for i, e in enumerate(emails)
        },
    }
    accounts.save_store(store)
    if emails:
        accounts.save_applied(emails[0], now - 10)
    return os_holder


def test_parse_command_recognizes_aliases_and_ignores_normal_text():
    assert chatcmd.parse_command("/claude") == ("/claude", "")
    assert chatcmd.parse_command("  /Gemini@jarvis_bot  2 ") == ("/gemini", "2")
    assert chatcmd.parse_command("/ENGINE claude") == ("/engine", "claude")
    assert chatcmd.parse_command("/switch account") == ("/switch", "account")
    assert chatcmd.parse_command("/account next") == ("/account", "next")
    assert chatcmd.parse_command("/antigravity") == ("/antigravity", "")
    assert chatcmd.parse_command("/agy") == ("/agy", "")
    assert chatcmd.parse_command("/accounts") == ("/accounts", "")
    assert chatcmd.parse_command("/help") == ("/help", "")
    assert chatcmd.parse_command("  /HELP@jarvis_bot  guard ") == ("/help", "guard")
    assert chatcmd.parse_command("/commands engine") == ("/commands", "engine")

    assert chatcmd.parse_command("/status") is None
    assert chatcmd.parse_command("/clear") is None
    assert chatcmd.parse_command("/engines") is None
    assert chatcmd.parse_command("please /claude") is None
    assert chatcmd.parse_command("please /help") is None
    assert chatcmd.parse_command("help me fix this") is None
    assert chatcmd.parse_command("switch to claude") is None


def test_switch_engine_manual_claude_gemini_toggle_auto_and_cli_checks(monkeypatch):
    _seed_store(monkeypatch, ["a@gmail.com", "b@gmail.com"])
    pushed = []

    async def fake_push():
        pushed.append(accounts.load_store())
        return ["andijon", "namangan"]

    monkeypatch.setattr(cluster, "push_accounts_to_peers", fake_push)
    monkeypatch.setattr(accounts, "NODE_NAME", "mac")   # synced_nodes starts with the node that switched

    # 1. Switch to Claude
    r1 = asyncio.run(accounts.switch_engine("claude"))
    assert r1.switched is True and r1.changed is True
    assert r1.old_engine == "antigravity" and r1.new_engine == "claude"
    assert r1.preferred_engine == "claude"
    assert r1.synced_nodes == ["mac", "andijon", "namangan"]
    assert accounts.active_engine("antigravity") == "claude"
    assert accounts.configured_engine("antigravity") == "claude"
    # Manual Claude is NOT temporary quota fallback
    assert accounts.is_claude_fallback("antigravity") is False
    assert "Claude (manual" in accounts.status_text()

    # 2. Toggle (/switch with empty target) goes back to Antigravity
    r2 = asyncio.run(accounts.switch_engine(""))
    assert r2.switched is True and r2.changed is True
    assert r2.old_engine == "claude" and r2.new_engine == "antigravity"
    assert accounts.active_engine("antigravity") == "antigravity"

    # 3. Manual Antigravity works even if JARVIS_ENGINE env is "claude"
    monkeypatch.setattr(accounts, "JARVIS_ENGINE", "claude")
    r3 = asyncio.run(accounts.switch_engine("gemini"))
    assert r3.switched is True and r3.new_engine == "antigravity"
    assert accounts.active_engine("claude") == "antigravity"

    # 4. Auto returns to configured default JARVIS_ENGINE
    r4 = asyncio.run(accounts.switch_engine("auto"))
    assert r4.switched is True and r4.preferred_engine == "" and r4.new_engine == "claude"
    assert accounts.active_engine("claude") == "claude"

    # 5. Missing CLIs fail safely
    monkeypatch.setattr(accounts, "claude_cli", lambda: "")
    r5 = asyncio.run(accounts.switch_engine("claude"))
    assert r5.switched is False and r5.reason == "claude_cli_missing"

    monkeypatch.setattr(accounts, "AGY_CLI", "")
    r6 = asyncio.run(accounts.switch_engine("antigravity"))
    assert r6.switched is False and r6.reason == "agy_cli_missing"


def test_switch_to_gemini_picks_healthy_account_when_current_is_limited(monkeypatch):
    os_holder = _seed_store(monkeypatch, ["a@gmail.com", "b@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=["andijon"]))
    now = time.time()

    st = accounts.load_store()
    st["fallback_engine"] = "claude"
    st["fallback_at"] = now - 60
    st["fallback_until"] = now + 3600
    st["accounts"]["a@gmail.com"]["limited_until"] = now + 3600
    st["accounts"]["b@gmail.com"]["limited_until"] = now - 5
    accounts.save_store(st)

    async def fake_probe(timeout=20.0):
        if os_holder["cred"]["id_token_email"] == "a@gmail.com":
            return {"gemini_5h": {"remaining": 0.0, "utilization": 1.0, "resets_at": now + 1800, "status": "rejected"}}
        return {"gemini_5h": {"remaining": 0.85, "utilization": 0.15, "resets_at": now + 18000, "status": "allowed"}}

    monkeypatch.setattr(accounts, "probe_current_quota", fake_probe)

    res = asyncio.run(accounts.switch_engine("gemini"))
    assert res.switched is True
    assert res.new_engine == "antigravity"
    assert res.account_switched is True
    assert res.old_email == "a@gmail.com"
    assert res.active_email == "b@gmail.com"
    assert res.account_limited is False
    assert accounts.is_claude_fallback("antigravity") is False
    assert os_holder["cred"]["id_token_email"] == "b@gmail.com"


def test_resolve_and_switch_account_by_index_prefix_and_next(monkeypatch):
    os_holder = _seed_store(monkeypatch, ["alpha.one@gmail.com", "alpha.two@gmail.com", "beta@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=["andijon", "namangan"]))

    # Index 3 -> beta@gmail.com
    r1 = asyncio.run(accounts.switch_to_account("3"))
    assert r1.switched is True and r1.new_email == "beta@gmail.com"
    assert os_holder["cred"]["id_token_email"] == "beta@gmail.com"

    # Unique prefix/substring
    r2 = asyncio.run(accounts.switch_to_account("one"))
    assert r2.switched is True and r2.new_email == "alpha.one@gmail.com"

    # Ambiguous substring
    r3 = asyncio.run(accounts.switch_to_account("alpha"))
    assert r3.switched is False and r3.reason == "ambiguous_account:alpha"

    # Next switches away from alpha.one@gmail.com
    r4 = asyncio.run(accounts.switch_to_account(""))
    assert r4.switched is True and r4.new_email != "alpha.one@gmail.com"


def test_chatcmd_flows_and_runner_hold_clearing(monkeypatch):
    os_holder = _seed_store(monkeypatch, ["first@gmail.com", "second@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=["andijon", "namangan"]))
    runner.USAGE_LIMIT.write_text(json.dumps({"until": time.time() + 3600, "refs": ["t1"], "engine": "Gemini"}))

    # /engine status
    status_out = asyncio.run(chatcmd.execute("/engine"))
    assert "Antigravity (Gemini)" in status_out
    assert "first@gmail.com" in status_out
    assert "second@gmail.com" in status_out

    # /claude clears runner hold and switches to Claude
    claude_out = asyncio.run(chatcmd.execute("/claude"))
    assert "Claude" in claude_out
    assert "andijon" in claude_out and "namangan" in claude_out
    assert "until" not in json.loads(runner.USAGE_LIMIT.read_text())
    assert accounts.active_engine() == "claude"

    # /account while on Claude also moves the engine to Gemini (ticket d57ce948)
    acct_out = asyncio.run(chatcmd.execute("/account 2"))
    assert "second@gmail.com" in acct_out
    assert "Engine switched from **Claude**" in acct_out
    assert accounts.active_engine() == "antigravity"
    assert os_holder["cred"]["id_token_email"] == "second@gmail.com"

    # /account listing
    list_out = asyncio.run(chatcmd.execute("/account"))
    assert "1." in list_out and "2." in list_out and "second@gmail.com" in list_out

    # /claude then /switch toggles back to Antigravity
    asyncio.run(chatcmd.execute("/claude"))
    sw_out = asyncio.run(chatcmd.execute("/switch"))
    assert "Antigravity (Gemini)" in sw_out
    assert accounts.active_engine() == "antigravity"

    # /gemini 1 switches to Antigravity and picks account 1
    gem_out = asyncio.run(chatcmd.execute("/gemini 1"))
    assert "Antigravity (Gemini)" in gem_out
    assert "first@gmail.com" in gem_out
    assert os_holder["cred"]["id_token_email"] == "first@gmail.com"

    # /switch next switches account
    sw_next = asyncio.run(chatcmd.execute("/switch next"))
    assert "second@gmail.com" in sw_next

    # /engine auto clears manual preference
    auto_out = asyncio.run(chatcmd.execute("/engine auto"))
    assert "default" in auto_out
    assert accounts.manual_engine() == ""


def test_appserver_handles_slash_commands_in_project_and_updates_chats(tmp_path, monkeypatch, sign_in):
    _seed_store(monkeypatch, ["a@gmail.com", "b@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=["andijon", "namangan"]))
    monkeypatch.setattr(appserver, "CHATS", tmp_path / "chats")
    monkeypatch.setattr(appserver, "SESSIONS", tmp_path / "sessions.json")
    monkeypatch.setattr(appserver, "READS", tmp_path / "reads.json")
    monkeypatch.setattr(appserver, "REPLIES", tmp_path / "replies.json")
    monkeypatch.setattr(appserver, "PROJECTS", {"Jarvis": {}})
    monkeypatch.setattr(appserver, "reload_projects", lambda: None)
    monkeypatch.setattr(appserver, "_brains", {})
    sign_in("t0k")

    tg_sent = []
    brain_calls = []

    class FakeMainBrain:
        session_id = "main-1"
        lock = asyncio.Lock()
        stopped = 0

        async def stop_if_idle(self):
            self.stopped += 1

        async def reply(self, text, on_step=None):
            brain_calls.append(text)
            return "LLM reply"

    main_b = FakeMainBrain()
    monkeypatch.setattr(appserver, "main_brain", main_b)

    async def fake_tg(text):
        tg_sent.append(text)

    monkeypatch.setattr(appserver, "tell_telegram", fake_tg)

    client = TestClient(appserver.app)
    auth = {"Authorization": "Bearer t0k"}

    # 1. Project chat: /claude executes without invoking LLM brain and does not push to Telegram
    proj_chat = appserver.new_chat("Jarvis")
    res1 = client.post(f"/api/chats/{proj_chat['id']}/messages", json={"text": "/claude"}, headers=auth)
    assert res1.status_code == 200
    body1 = res1.json()
    assert body1["command"] is True
    assert "Claude" in body1["text"]
    assert "andijon" in body1["text"]
    assert brain_calls == []
    assert tg_sent == []
    assert main_b.stopped == 1
    assert accounts.active_engine() == "claude"
    # Title stays "New chat" on slash command
    assert appserver.load_chat(proj_chat["id"])["title"] == "New chat"

    # 2. Updates chat (shared with Telegram): /account 2 mirrors to Telegram and switches account
    appserver.save_chat(appserver._updates_chat())
    res2 = client.post(f"/api/chats/{appserver.UPDATES}/messages", json={"text": "/account 2"}, headers=auth)
    assert res2.status_code == 200
    body2 = res2.json()
    assert body2["command"] is True
    assert "b@gmail.com" in body2["text"]
    assert accounts.active_email() == "b@gmail.com"
    assert len(tg_sent) == 2
    assert tg_sent[0] == "From the website: /account 2"
    assert "b@gmail.com" in tg_sent[1]


def test_appserver_preserves_separate_engine_sessions_per_chat(tmp_path, monkeypatch):
    _seed_store(monkeypatch, ["a@gmail.com"])
    monkeypatch.setattr(appserver, "CHATS", tmp_path / "chats")
    monkeypatch.setattr(appserver, "NODE_NAME", "mac")
    monkeypatch.setattr(appserver, "_brains", {})

    chat = appserver.new_chat("Jarvis", "Test")
    chat["engine_sessions"] = {"mac": {"antigravity": "agy-conv-9", "claude": "claude-sess-7"}}
    chat["sessions"] = {"mac": "agy-conv-9"}
    chat["session_engine"] = "antigravity"
    appserver.save_chat(chat)

    b1 = appserver._brain(chat)
    assert b1.engine_sessions == {"antigravity": "agy-conv-9", "claude": "claude-sess-7"}
    assert b1.session_id == ""


def test_cluster_sync_propagates_manual_engine_even_with_no_accounts_and_node_agent_respects_it(tmp_path, monkeypatch):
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
    monkeypatch.setattr(accounts, "claude_cli", lambda: "/usr/local/bin/claude")
    monkeypatch.setattr(accounts, "read_os_credential", lambda: None)
    monkeypatch.setattr(accounts, "write_os_credential", lambda p: True)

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
        # Push from Mac via push_accounts_to_peers with NO saved accounts (engine-only switch)
        mac_dir = tmp_path / "mac_state"
        mac_dir.mkdir()
        mac_store = {
            "active_email": "",
            "switched_at": 0.0,
            "switched_by": "",
            "preferred_engine": "claude",
            "engine_at": 2000.0,
            "engine_by": "mac",
            "fallback_engine": "",
            "fallback_at": 0.0,
            "fallback_until": 0.0,
            "fallback_by": "",
            "fallback_reason": "",
            "accounts": {},
        }
        r = client.post("/cluster/account", json={"store": mac_store}, headers=headers)
        assert r.status_code == 200
        assert r.json()["preferred_engine"] == "claude"
        assert accounts.active_engine("antigravity") == "claude"
        assert accounts.is_claude_fallback("antigravity") is False

        # node_agent.answer_question respects manual Claude switch
        monkeypatch.setattr(node_agent, "collect_telemetry", AsyncMock(return_value={"node": "andijon"}))
        monkeypatch.setattr(node_agent, "_find_cli_binary", lambda: ("agy", "/usr/bin/agy"))
        cmds = []

        class FakeProc:
            pid = 99
            returncode = 0

            async def communicate(self):
                return json.dumps({"result": "ok on claude", "is_error": False}).encode(), b""

        async def fake_exec(*cmd, **kw):
            cmds.append(cmd)
            return FakeProc()

        monkeypatch.setattr(node_agent.asyncio, "create_subprocess_exec", fake_exec)
        ans = asyncio.run(node_agent.answer_question("status?"))
        assert ans["ok"] is True and cmds[0][0] == "/usr/local/bin/claude"

        # Older engine_at cannot overwrite newer manual switch
        stale_store = {**mac_store, "preferred_engine": "antigravity", "engine_at": 1500.0}
        client.post("/cluster/account", json={"store": stale_store}, headers=headers)
        assert accounts.active_engine("antigravity") == "claude"

        # Newer engine_at switches back to Antigravity
        newer_store = {**mac_store, "preferred_engine": "antigravity", "engine_at": 2500.0}
        client.post("/cluster/account", json={"store": newer_store}, headers=headers)
        assert accounts.active_engine("antigravity") == "antigravity"


def test_cluster_push_accounts_works_with_empty_accounts_when_engine_set(tmp_path, monkeypatch):
    _seed_store(monkeypatch, [])
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
    monkeypatch.setattr(cluster, "NODE_NAME", "mac")
    monkeypatch.setattr(cluster, "node_urls", lambda: {"andijon": "https://andijon.test"})

    st = accounts.load_store()
    st["preferred_engine"] = "claude"
    st["engine_at"] = 1234.0
    st["engine_by"] = "mac"
    accounts.save_store(st)

    posted = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append((str(request.url), json.loads(request.content)))
        return httpx.Response(200, json={"ok": True})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await cluster.push_accounts_to_peers(client=c)

    synced = asyncio.run(run())
    assert synced == ["andijon"]
    assert posted[0][1]["store"]["preferred_engine"] == "claude"


def test_runner_does_not_auto_revert_manual_claude(monkeypatch):
    _seed_store(monkeypatch, ["a@gmail.com", "b@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=[]))
    monkeypatch.setattr(runner, "JARVIS_ENGINE", "antigravity")
    asyncio.run(accounts.switch_engine("claude"))

    called = []

    async def spy_check(probe_early=False):
        called.append(probe_early)
        return None

    monkeypatch.setattr(accounts, "check_available_after_limit", spy_check)
    monkeypatch.setattr(runner.board, "queued", AsyncMock(return_value=[]))

    r = runner.Runner(AsyncMock())
    asyncio.run(r._tick())
    assert called == []
    assert accounts.active_engine("antigravity") == "claude"


def test_switch_engine_mcp_tool_and_brain_stop_if_idle(monkeypatch):
    _seed_store(monkeypatch, ["a@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=["andijon"]))

    srv = tools.make_server("Telegram")
    res = asyncio.run(srv.call_tool("switch_engine", {"engine": "claude"}))
    assert "Switched engine from antigravity to claude" in res.content[0].text
    assert accounts.active_engine() == "claude"

    b = brain_mod.Brain("chat")
    terminated = []

    class IdleProc:
        pid = 555
        returncode = None

        class _Stdin:
            def close(self):
                pass

        stdin = _Stdin()

        def terminate(self):
            terminated.append(True)

        async def wait(self):
            self.returncode = 0
            return 0

    b.proc = IdleProc()
    b.engine_sessions = {"antigravity": "conv-1"}
    asyncio.run(b.stop_if_idle())
    assert terminated == [True]
    assert b.proc is None
    assert b.was_stopped is False
    assert b.engine_sessions == {"antigravity": "conv-1"}


def test_jarvis_py_compiles_cleanly():
    py_compile.compile(str(Path(__file__).resolve().parent.parent / "jarvis.py"), doraise=True)


def test_help_command_lists_and_filters_commands_without_waking_brain(tmp_path, monkeypatch, sign_in):
    full = asyncio.run(chatcmd.execute("/help"))
    for expected in (
        "/help", "/engine", "/switch", "/claude", "/gemini", "/account",
        "/status", "/stop", "/guard", "/logoutall", "/call", "/transcript",
        "/2fa", "/joblogin", "/jobcode", "/clear",
    ):
        assert expected in full

    assert asyncio.run(chatcmd.execute("/commands")) == full

    # Filtering by command or topic
    filtered = asyncio.run(chatcmd.execute("/help guard"))
    assert "/guard" in filtered
    assert "/2fa" not in filtered
    assert "Send `/help` for all commands." in filtered

    # Unknown filter still shows a helpful fallback list
    unknown = asyncio.run(chatcmd.execute("/help nonexistent_xyz"))
    assert "No command matching `nonexistent_xyz`" in unknown
    assert "/status" in unknown

    # Non-slash "help ..." stays normal text, never treated as a command
    assert chatcmd.is_command("help me") is False

    # Works in app/web chat too without invoking main_brain or altering engine state
    _seed_store(monkeypatch, ["a@gmail.com"])
    monkeypatch.setattr(appserver, "CHATS", tmp_path / "chats")
    monkeypatch.setattr(appserver, "SESSIONS", tmp_path / "sessions.json")
    monkeypatch.setattr(appserver, "READS", tmp_path / "reads.json")
    monkeypatch.setattr(appserver, "REPLIES", tmp_path / "replies.json")
    monkeypatch.setattr(appserver, "PROJECTS", {"Jarvis": {}})
    monkeypatch.setattr(appserver, "reload_projects", lambda: None)
    monkeypatch.setattr(appserver, "_brains", {})
    sign_in("t0k")

    brain_calls = []

    class FakeMainBrain:
        session_id = "main-1"
        lock = asyncio.Lock()

        async def stop_if_idle(self):
            pass

        async def reply(self, text, on_step=None):
            brain_calls.append(text)
            return "LLM"

    monkeypatch.setattr(appserver, "main_brain", FakeMainBrain())
    client = TestClient(appserver.app)
    proj_chat = appserver.new_chat("Jarvis")
    r = client.post(
        f"/api/chats/{proj_chat['id']}/messages",
        json={"text": "/help"},
        headers={"Authorization": "Bearer t0k"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["command"] is True
    assert "**Jarvis Commands**" in body["text"]
    assert "/status" in body["text"]
    assert brain_calls == []
    assert appserver.load_chat(proj_chat["id"])["title"] == "New chat"

    # Also verify tgfmt.md renders /help cleanly for Telegram without unescaped characters
    rendered = tgfmt.md(full)
    assert "<b>Jarvis Commands</b>" in rendered
    assert "<code>/help [topic]</code>" in rendered
