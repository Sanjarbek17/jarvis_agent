"""Tests for automatic Antigravity account switching and Mac/Andijon/Namangan cluster sync."""
import asyncio
import base64
import json
import logging
import stat
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.testclient import TestClient

from core import accounts, brain as brain_mod, cluster, mac as mac_mod, runner, state_sync, tools, usagewatch
from core.board import Ticket
from scripts import node_agent

REAL_READ_OS = accounts.read_os_credential
REAL_WRITE_OS = accounts.write_os_credential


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


def _seed_store(monkeypatch, tmp_path: Path, emails_active_first: list[str]):
    os_holder = {"cred": _cred(emails_active_first[0], tag="init")}

    def fake_read():
        return os_holder["cred"]

    def fake_write(payload: dict):
        os_holder["cred"] = payload
        return True

    monkeypatch.setattr(accounts, "read_os_credential", fake_read)
    monkeypatch.setattr(accounts, "write_os_credential", fake_write)
    monkeypatch.setattr(accounts, "NODE_NAME", "mac")

    now = time.time()
    store = {
        "active_email": emails_active_first[0],
        "switched_at": now - 10,
        "switched_by": "mac",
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
            for e in emails_active_first
        },
    }
    accounts.save_store(store)
    accounts.save_applied(emails_active_first[0], now - 10)
    return os_holder


def test_linux_credential_file_roundtrip_and_0600(tmp_path, monkeypatch):
    primary = tmp_path / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    secondary = tmp_path / ".gemini" / "jetski-standalone-oauth-token"
    secondary.parent.mkdir(parents=True, exist_ok=True)
    secondary.write_text("{}")

    monkeypatch.setattr(accounts, "IS_MAC", False)
    monkeypatch.setattr(accounts, "LINUX_TOKEN_PATHS", [primary, secondary])
    monkeypatch.setattr(accounts, "read_os_credential", REAL_READ_OS)
    monkeypatch.setattr(accounts, "write_os_credential", REAL_WRITE_OS)

    payload = _cred("a@gmail.com", tag="linux")
    assert accounts.write_os_credential(payload) is True
    assert stat.S_IMODE(primary.stat().st_mode) == 0o600
    assert json.loads(primary.read_text())["id_token_email"] == "a@gmail.com"
    assert json.loads(secondary.read_text())["id_token_email"] == "a@gmail.com"
    assert accounts.read_os_credential()["id_token_email"] == "a@gmail.com"
    snap = accounts.snap_token_paths()
    assert all(str(p).startswith(str(tmp_path)) for p in snap)    # never the real snap home (e282742a)


def test_snap_token_path_is_isolated_in_tests(tmp_path):
    """Writing a credential in tests must never reach the real agy login (ticket e282742a)."""
    real = Path.home() / "snap" / "antigravity-cli"
    assert all(real not in p.parents for p in accounts.snap_token_paths())


def test_writing_a_real_login_file_fails_the_test():
    """Hard guard: even an unpatched path can't overwrite the node's agy login (ticket e282742a)."""
    import pytest
    real = Path.home() / "snap" / "antigravity-cli" / "common" / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    before = real.stat().st_mtime if real.exists() else None
    with pytest.raises(AssertionError, match="real login file"):
        accounts._write_json_0600(real, {"x": 1})
    assert (real.stat().st_mtime if real.exists() else None) == before


def test_mac_keychain_stdin_and_base64_decode(monkeypatch):
    monkeypatch.setattr(accounts, "IS_MAC", True)
    monkeypatch.setattr(accounts, "read_os_credential", REAL_READ_OS)
    monkeypatch.setattr(accounts, "write_os_credential", REAL_WRITE_OS)
    stored = {}

    def fake_run(cmd, input=None, capture_output=True, text=True, timeout=5):
        if cmd[0] == "security" and cmd[1] == "-i":
            # Ensure raw secret is passed via stdin, never in argv, and no -T/-A ACL flags
            # that would call SecKeychainItemSetAccess and trigger a SecurityAgent prompt on Mac.
            assert all("SECRET_ACCESS" not in str(a) for a in cmd)
            assert input and "-w go-keyring-base64:" in input
            tokens = input.split()
            assert "-T" not in tokens and "-A" not in tokens
            val = input.strip().split("-w ", 1)[1]
            stored["val"] = val
            return NS(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["security", "find-generic-password"]:
            return NS(returncode=0, stdout=stored.get("val", ""), stderr="")
        return NS(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(accounts.subprocess, "run", fake_run)
    payload = _cred("mac@gmail.com", tag="kc")
    assert accounts.write_os_credential(payload) is True
    assert stored["val"].startswith("go-keyring-base64:")
    raw = base64.b64decode(stored["val"].split(":", 1)[1]).decode()
    assert json.loads(raw)["id_token_email"] == "mac@gmail.com"
    assert accounts.read_os_credential()["id_token_email"] == "mac@gmail.com"


def test_manual_switch_detection_enrolls_and_bumps_generation(tmp_path, monkeypatch):
    os_holder = _seed_store(monkeypatch, tmp_path, ["first@gmail.com"])
    g0 = accounts.generation()

    # Sanjar manually logs into a second account on Mac
    os_holder["cred"] = _cred("second@gmail.com", tag="manual")
    changed = accounts.reconcile_local()
    assert changed is True
    assert accounts.generation() > g0
    assert accounts.active_email() == "second@gmail.com"
    assert set(accounts.list_emails()) == {"first@gmail.com", "second@gmail.com"}

    # Token refresh on the same account updates payload without changing active email
    os_holder["cred"] = _cred("second@gmail.com", tag="refreshed", expiry="2026-12-03T18:00:00Z")
    assert accounts.reconcile_local() is True
    assert accounts.active_email() == "second@gmail.com"
    assert accounts.load_store()["accounts"]["second@gmail.com"]["payload"]["token"]["access_token"].startswith("SECRET_ACCESS_refreshed")


def test_auto_switch_on_limit_skips_exhausted_candidate_and_syncs_peers(tmp_path, monkeypatch, caplog):
    os_holder = _seed_store(monkeypatch, tmp_path, ["a@gmail.com", "b@gmail.com", "c@gmail.com"])
    pushed = []

    async def fake_push():
        pushed.append(accounts.active_email())
        return ["andijon", "namangan"]

    monkeypatch.setattr(cluster, "push_accounts_to_peers", fake_push)
    monkeypatch.setattr(accounts, "NODE_NAME", "mac")   # synced_nodes starts with the node that switched

    async def fake_probe(timeout=20.0):
        cur = os_holder["cred"]["id_token_email"]
        if cur == "b@gmail.com":
            return {
                "gemini_5h": {"remaining": 0.8, "utilization": 0.2, "resets_at": time.time() + 3600, "status": "allowed"},
                "gemini_weekly": {"remaining": 0.0, "utilization": 1.0, "resets_at": time.time() + 86400},
            }
        return {
            "gemini_5h": {"remaining": 0.9, "utilization": 0.1, "resets_at": time.time() + 18000, "status": "allowed"},
            "gemini_weekly": {"remaining": 0.95, "utilization": 0.05, "resets_at": time.time() + 86400 * 6},
        }

    monkeypatch.setattr(accounts, "probe_current_quota", fake_probe)

    with caplog.at_level(logging.DEBUG):
        res = asyncio.run(accounts.handle_usage_limit("a@gmail.com", resets_at=time.time() + 1800))

    assert res.switched is True
    assert res.newly_switched is True
    assert res.old_email == "a@gmail.com"
    assert res.new_email == "c@gmail.com"
    assert res.synced_nodes == ["mac", "andijon", "namangan"]
    assert os_holder["cred"]["id_token_email"] == "c@gmail.com"
    assert pushed == ["c@gmail.com"]

    # Concurrent second worker reporting the same exhausted account `a@gmail.com` does NOT mark `c@gmail.com` limited
    res2 = asyncio.run(accounts.handle_usage_limit("a@gmail.com", resets_at=time.time() + 1800))
    assert res2.switched is True
    assert res2.newly_switched is False
    assert res2.new_email == "c@gmail.com"
    assert accounts.active_email() == "c@gmail.com"

    # Secret hygiene: no tokens/writer_ids anywhere in logs, summary, or status text
    combined = caplog.text + json.dumps(accounts.status_summary()) + accounts.status_text()
    assert "SECRET_ACCESS" not in combined
    assert "SECRET_REFRESH" not in combined
    assert "SECRET_WRITER" not in combined
    assert stat.S_IMODE(accounts.ACCOUNTS_FILE.stat().st_mode) == 0o600


def test_all_accounts_limited_returns_earliest_reset_and_restores_cred(tmp_path, monkeypatch):
    os_holder = _seed_store(monkeypatch, tmp_path, ["a@gmail.com", "b@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=[]))

    now = time.time()
    async def all_empty(timeout=20.0):
        return {
            "gemini_5h": {"remaining": 0.0, "utilization": 1.0, "resets_at": now + 1200, "status": "rejected"},
        }

    monkeypatch.setattr(accounts, "probe_current_quota", all_empty)
    res = asyncio.run(accounts.handle_usage_limit("a@gmail.com", resets_at=now + 3600))
    assert res.switched is False
    assert res.reason == "all_accounts_limited"
    assert abs(res.earliest_reset - (now + 1200)) < 5
    assert os_holder["cred"]["id_token_email"] == "a@gmail.com"


def test_usagewatch_parses_agy_usage_json_and_detects_weekly_exhaustion():
    raw = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [{
                    "name": "Gemini Models",
                    "buckets": [
                        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.0, "reset_time": "2026-12-10T09:17:27Z"},
                        {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.91, "reset_time": "2026-12-03T19:17:27Z"},
                    ],
                }]
            },
        },
    }
    parsed = usagewatch.parse_gemini_quota_summary(raw)
    assert parsed["gemini_weekly"]["remaining"] == 0.0
    assert parsed["gemini_5h"]["remaining"] == 0.91

    future_5h = time.time() + 1000
    future_wk = time.time() + 86400
    notes = usagewatch.observe_gemini({
        "gemini_5h": {"utilization": 0.09, "remaining": 0.91, "resets_at": future_5h, "status": "allowed"},
        "gemini_weekly": {"utilization": 1.0, "remaining": 0.0, "resets_at": future_wk},
    })
    assert len(notes) == 1 and "weekly limit is used up" in notes[0]
    assert usagewatch._load()["gemini"]["reset_due"] == int(future_wk)


def test_runner_auto_switches_in_place_and_finishes_ticket(tmp_path, monkeypatch):
    os_holder = _seed_store(monkeypatch, tmp_path, ["a@gmail.com", "b@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=["andijon", "namangan"]))
    monkeypatch.setattr(runner, "JARVIS_ENGINE", "antigravity")
    monkeypatch.setattr(accounts, "JARVIS_ENGINE", "antigravity")

    notes, writes, calls = [], [], []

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
        email = os_holder["cred"]["id_token_email"]
        calls.append(email)
        if email == "a@gmail.com":
            events = [{"event": "result", "result": {"status": "ERROR", "error": "RESOURCE_EXHAUSTED: quota exceeded"}}]
        else:
            events = [{"event": "result", "result": {"status": "SUCCESS", "response": "All done on backup account."}}]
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

    assert calls == ["a@gmail.com", "b@gmail.com"]
    assert writes[-1]["jarvis"] == "Done"
    assert any("auto-switched to b@gmail.com" in n and "andijon, namangan" in n for n in notes)
    assert not runner.USAGE_LIMIT.exists() or "until" not in json.loads(runner.USAGE_LIMIT.read_text())


def test_brain_auto_switches_on_quota_error_and_restarts_on_gen_change(tmp_path, monkeypatch):
    os_holder = _seed_store(monkeypatch, tmp_path, ["a@gmail.com", "b@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=["andijon"]))
    monkeypatch.setattr(brain_mod, "JARVIS_ENGINE", "antigravity")
    monkeypatch.setattr(accounts, "JARVIS_ENGINE", "antigravity")

    started_emails = []

    class FakeStdin:
        def write(self, data):
            pass

        async def drain(self):
            pass

    class FakeStdout:
        def __init__(self, lines):
            self._lines = list(lines)

        async def readline(self):
            return self._lines.pop(0) if self._lines else b""

    class FakeProc:
        def __init__(self, email):
            self.pid = 100
            self.returncode = None
            self.stdin = FakeStdin()
            if email == "a@gmail.com":
                ev = {"event": "result", "result": {"status": "ERROR", "error": "individual quota reached"}}
                self.stdout = FakeStdout([json.dumps(ev).encode() + b"\n"])
            else:
                ev1 = {"event": "step_update", "step_update": {"text_delta": "Hello sir.", "conversation_id": "c2"}}
                ev2 = {"event": "result", "result": {"status": "SUCCESS", "conversation_id": "c2"}}
                self.stdout = FakeStdout([json.dumps(ev1).encode() + b"\n", json.dumps(ev2).encode() + b"\n"])

        def terminate(self):
            self.returncode = 0

        def kill(self):
            self.returncode = -9

        async def wait(self):
            self.returncode = 0
            return 0

    async def fake_exec(*cmd, **kw):
        email = os_holder["cred"]["id_token_email"]
        started_emails.append(email)
        return FakeProc(email)

    monkeypatch.setattr(brain_mod.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(brain_mod.memory, "context_for", AsyncMock(return_value=""))
    monkeypatch.setattr(brain_mod.memory, "log_exchange", AsyncMock())

    b = brain_mod.Brain("chat")
    reply = asyncio.run(b.reply("status?"))
    assert reply == "Hello sir."
    assert started_emails == ["a@gmail.com", "b@gmail.com"]


def test_cluster_endpoints_and_acquire_sync_accounts_across_nodes(tmp_path, monkeypatch, no_supervisor):
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
    no_supervisor()

    # 1. Standby Andijon has sanjarbek200217@gmail.com in its local token file
    and_root = tmp_path / "andijon"
    and_state = and_root / "var" / "state"
    and_state.mkdir(parents=True, exist_ok=True)
    and_tok = and_root / "antigravity-oauth-token"

    monkeypatch.setattr(state_sync, "VAR", and_root / "var")
    monkeypatch.setattr(cluster, "STATE", and_state)
    monkeypatch.setattr(state_sync, "STATE", and_state)
    monkeypatch.setattr(state_sync, "HERE", and_root)
    monkeypatch.setattr(cluster, "LEASE_FILE", and_state / "cluster_lease.json")
    monkeypatch.setattr(cluster, "LOCAL_FILE", and_state / "cluster_local.json")
    monkeypatch.setattr(cluster, "NODE_NAME", "andijon")
    monkeypatch.setattr(cluster, "IS_MAC", False)
    monkeypatch.setattr(node_agent, "STATE", and_state)
    monkeypatch.setattr(accounts, "ACCOUNTS_FILE", and_state / "agy_accounts.json")
    monkeypatch.setattr(accounts, "APPLIED_FILE", and_state / "agy_applied.json")
    monkeypatch.setattr(accounts, "LINUX_TOKEN_PATHS", [and_tok])
    monkeypatch.setattr(accounts, "IS_MAC", False)
    monkeypatch.setattr(accounts, "NODE_NAME", "andijon")
    monkeypatch.setattr(accounts, "read_os_credential", lambda: json.loads(and_tok.read_text()) if and_tok.exists() else None)
    monkeypatch.setattr(accounts, "write_os_credential", lambda p: and_tok.write_text(json.dumps(p)) or True)
    and_tok.write_text(json.dumps(_cred("sanjarbek200217@gmail.com", tag="and")))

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
        # Unauthenticated rejected
        assert client.get("/cluster/account").status_code == 401
        got = client.get("/cluster/account", headers=headers)
        assert got.status_code == 200
        and_store = got.json()["store"]
        assert "sanjarbek200217@gmail.com" in and_store["accounts"]
        assert and_store["switched_at"] == 0.0  # standby didn't claim primary

        # Mac pushes javohirtc@gmail.com as active -> Andijon writes it immediately to token file
        mac_store = {
            "active_email": "javohirtc@gmail.com",
            "switched_at": 2000.0,
            "switched_by": "mac",
            "accounts": {
                "javohirtc@gmail.com": {"email": "javohirtc@gmail.com", "payload": _cred("javohirtc@gmail.com", tag="mac"), "updated_at": 2000.0},
                "sanjarbek200217@gmail.com": {"email": "sanjarbek200217@gmail.com", "payload": _cred("sanjarbek200217@gmail.com", tag="and"), "updated_at": 1500.0},
            },
        }
        pr = client.post("/cluster/account", json={"store": mac_store}, headers=headers)
        assert pr.status_code == 200
        assert pr.json()["active_email"] == "javohirtc@gmail.com"
        assert pr.json()["applied"] is True
        assert json.loads(and_tok.read_text())["id_token_email"] == "javohirtc@gmail.com"

        # Verify state tar unpack preserves/merges accounts and applies new switch
        mac_store2 = {
            **mac_store,
            "active_email": "sanjarbek200217@gmail.com",
            "switched_at": 3000.0,
        }
        src_dir = tmp_path / "tar_src" / "var" / "state"
        src_dir.mkdir(parents=True)
        (src_dir / "agy_accounts.json").write_text(json.dumps(mac_store2))
        monkeypatch.setattr(cluster, "STATE", src_dir)
        monkeypatch.setattr(state_sync, "STATE", src_dir)
        blob, _ = state_sync.pack_state(cluster.NODE_NAME, cluster.tier_of(), seq=10, state_ts=3000.0)
        monkeypatch.setattr(cluster, "STATE", and_state)
        monkeypatch.setattr(state_sync, "STATE", and_state)

        sr = client.post("/cluster/sync", content=blob, headers={**headers, "X-Cluster-Holder": "mac"})
        assert sr.status_code == 200
        assert json.loads(and_tok.read_text())["id_token_email"] == "sanjarbek200217@gmail.com"


def test_switch_account_mcp_tool(tmp_path, monkeypatch):
    os_holder = _seed_store(monkeypatch, tmp_path, ["a@gmail.com", "b@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=["andijon", "namangan"]))
    srv = tools.make_server("Telegram")
    res = asyncio.run(srv.call_tool("switch_account", {"email": "b@gmail.com"}))
    text = str(res)
    assert "b@gmail.com" in text
    assert "andijon, namangan" in text
    assert os_holder["cred"]["id_token_email"] == "b@gmail.com"
    assert "SECRET_ACCESS" not in text


def test_runner_tick_resumes_when_account_becomes_available(tmp_path, monkeypatch):
    os_holder = _seed_store(monkeypatch, tmp_path, ["a@gmail.com", "b@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=["andijon"]))
    monkeypatch.setattr(runner, "JARVIS_ENGINE", "antigravity")
    monkeypatch.setattr(accounts, "JARVIS_ENGINE", "antigravity")

    # Mark a@ limited until future, b@ expired in past
    st = accounts.load_store()
    now = time.time()
    st["accounts"]["a@gmail.com"]["limited_until"] = now + 3600
    st["accounts"]["b@gmail.com"]["limited_until"] = now - 5
    accounts.save_store(st)

    tickets = [NS(ref="a1", project="Jarvis", due="")]
    monkeypatch.setattr(runner.board, "queued", AsyncMock(return_value=tickets))
    started = []

    async def go():
        r = runner.Runner(AsyncMock())

        async def work(t, adopt=None):
            started.append(t.ref)

        r._work = work
        runner.USAGE_LIMIT.write_text(json.dumps({"until": now + 3600, "refs": ["a1"], "engine": "Gemini"}))
        await r._tick()
        await asyncio.sleep(0)
        assert started == ["a1"]
        assert os_holder["cred"]["id_token_email"] == "b@gmail.com"

    asyncio.run(go())


def test_cluster_acquire_before_start_harvests_and_pushes_accounts(tmp_path, monkeypatch):
    async def _run():
        monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
        monkeypatch.setattr(cluster, "node_urls", lambda: {"andijon": "http://andijon.test"})
        monkeypatch.setattr(cluster, "check_internet", AsyncMock(return_value=True))

        mac_root = tmp_path / "mac"
        mac_state = mac_root / "var" / "state"
        mac_state.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(state_sync, "VAR", mac_root / "var")
        monkeypatch.setattr(cluster, "STATE", mac_state)
        monkeypatch.setattr(state_sync, "STATE", mac_state)
        monkeypatch.setattr(state_sync, "HERE", mac_root)
        monkeypatch.setattr(cluster, "LEASE_FILE", mac_state / "cluster_lease.json")
        monkeypatch.setattr(cluster, "LOCAL_FILE", mac_state / "cluster_local.json")
        monkeypatch.setattr(cluster, "NODE_NAME", "mac")
        monkeypatch.setattr(cluster, "IS_MAC", True)

        os_holder = {"cred": _cred("javohirtc@gmail.com", tag="mac")}
        monkeypatch.setattr(accounts, "NODE_NAME", "mac")
        monkeypatch.setattr(accounts, "read_os_credential", lambda: os_holder["cred"])
        monkeypatch.setattr(accounts, "write_os_credential", lambda p: os_holder.update({"cred": p}) or True)

        pushed_stores = []
        and_store = {
            "active_email": "",
            "switched_at": 0.0,
            "switched_by": "",
            "accounts": {
                "sanjarbek200217@gmail.com": {
                    "email": "sanjarbek200217@gmail.com",
                    "payload": _cred("sanjarbek200217@gmail.com", tag="and"),
                    "updated_at": 1000.0,
                }
            },
        }

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/cluster/status":
                return httpx.Response(200, json={"jarvis_running": False, "active_holder": "mac"})
            if request.url.path == "/cluster/account" and request.method == "GET":
                return httpx.Response(200, json={"ok": True, "store": and_store})
            if request.url.path == "/cluster/account" and request.method == "POST":
                pushed_stores.append(json.loads(request.content)["store"])
                return httpx.Response(200, json={"ok": True})
            if request.url.path == "/cluster/heartbeat":
                return httpx.Response(200, json={"ok": True, "need_yield": False})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        orig_client = cluster.httpx.AsyncClient
        monkeypatch.setattr(cluster.httpx, "AsyncClient", lambda **kw: orig_client(transport=transport, **kw))

        await cluster.acquire_before_start()
        assert set(accounts.list_emails()) == {"javohirtc@gmail.com", "sanjarbek200217@gmail.com"}
        assert accounts.active_email() == "javohirtc@gmail.com"
        assert len(pushed_stores) == 1
        assert set(pushed_stores[0]["accounts"].keys()) == {"javohirtc@gmail.com", "sanjarbek200217@gmail.com"}
        assert pushed_stores[0]["active_email"] == "javohirtc@gmail.com"

    asyncio.run(_run())


def test_node_agent_ask_auto_switches_on_quota_and_retries(tmp_path, monkeypatch):
    os_holder = _seed_store(monkeypatch, tmp_path, ["a@gmail.com", "b@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=[]))
    monkeypatch.setattr(node_agent, "collect_telemetry", AsyncMock(return_value={"node": "andijon"}))
    monkeypatch.setattr(node_agent, "_find_cli_binary", lambda: ("agy", "/usr/bin/agy"))

    calls = []

    class FakeProc:
        def __init__(self, email):
            self.pid = 42
            if email == "a@gmail.com":
                self.returncode = 1
                self._out = json.dumps({"status": "ERROR", "error": "MODEL_CAPACITY_EXHAUSTED"}).encode()
            else:
                self.returncode = 0
                self._out = json.dumps({"status": "SUCCESS", "response": "andijon ok"}).encode()

        async def communicate(self):
            return self._out, b""

    async def fake_exec(*cmd, **kw):
        email = os_holder["cred"]["id_token_email"]
        calls.append(email)
        return FakeProc(email)

    monkeypatch.setattr(node_agent.asyncio, "create_subprocess_exec", fake_exec)
    res = asyncio.run(node_agent.answer_question("status?"))
    assert res["ok"] is True
    assert res["answer"] == "andijon ok"
    assert calls == ["a@gmail.com", "b@gmail.com"]
