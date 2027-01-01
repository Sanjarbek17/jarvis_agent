"""Tests for 3-tier Jarvis failover cluster, Node Agent, and Linux compatibility."""
import asyncio
import io
import json
import os
import sqlite3
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.testclient import TestClient

from core import appserver, board, cluster, ramguard, runner, state_sync, tools
from core.brain import Brain
from scripts import mint_node_sessions, node_agent


@pytest.fixture(autouse=True)
def _default_primary(monkeypatch):
    # These failover tests exercise the legacy Mac-first tier order.
    monkeypatch.setenv("JARVIS_PRIMARY", "mac")


def _patch_cluster_dirs(monkeypatch, tmp_path: Path, node: str = "mac"):
    var_dir = tmp_path / "var"
    state_dir = var_dir / "state"
    cfg_dir = tmp_path / "config"
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(state_sync, "VAR", var_dir)
    monkeypatch.setattr(cluster, "STATE", state_dir)
    monkeypatch.setattr(state_sync, "STATE", state_dir)
    monkeypatch.setattr(state_sync, "HERE", tmp_path)
    monkeypatch.setattr(cluster, "LEASE_FILE", state_dir / "cluster_lease.json")
    monkeypatch.setattr(cluster, "LOCAL_FILE", state_dir / "cluster_local.json")
    monkeypatch.setattr(cluster, "NODE_NAME", node)
    monkeypatch.setattr(cluster, "IS_MAC", node == "mac")
    return var_dir, state_dir, cfg_dir


def test_pack_and_unpack_state_isolates_host_files(tmp_path, monkeypatch):
    src_root = tmp_path / "src"
    _, state_s, cfg_s = _patch_cluster_dirs(monkeypatch, src_root, "mac")

    db_path = state_s / "boards.db"
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE tickets (id TEXT PRIMARY KEY, title TEXT)")
    con.execute("INSERT INTO tickets VALUES ('t1', 'hello cluster')")
    con.commit()
    con.close()

    (state_s / "memory.md").write_text("remember me")
    (state_s / "sessions.json").write_text('{"mac": {"id": "abc"}}')
    (state_s / "workers.json").write_text('{"workers": [{"pid": 99999}]}')
    (state_s / "jarvis.session").write_bytes(b"secret-session")
    (state_s / "jarvis.session-journal").write_bytes(b"journal")
    (state_s / "app_files").mkdir()
    (state_s / "app_files" / "huge.bin").write_bytes(b"123456")
    (cfg_s / "projects.json").write_text('{"Jarvis": {}}')

    blob1, sha1 = state_sync.pack_state(cluster.NODE_NAME, cluster.tier_of(), seq=7, state_ts=1000.0)
    blob2, sha2 = state_sync.pack_state(cluster.NODE_NAME, cluster.tier_of(), seq=8, state_ts=1005.0)
    assert sha1 == sha2

    dst_root = tmp_path / "dst"
    _, dst_state, dst_cfg = _patch_cluster_dirs(monkeypatch, dst_root, "andijon")
    (dst_state / "sessions.json").write_text('{"andijon": {"id": "keep-me"}}')

    meta = state_sync.unpack_state(blob1)
    assert meta["seq"] == 7
    assert meta["from"] == "mac"
    assert (dst_state / "memory.md").read_text() == "remember me"
    assert (dst_cfg / "projects.json").read_text() == '{"Jarvis": {}}'
    assert json.loads((dst_state / "sessions.json").read_text()) == {"andijon": {"id": "keep-me"}}
    assert not (dst_state / "workers.json").exists()
    assert not (dst_state / "jarvis.session").exists()
    assert not (dst_state / "jarvis.session-journal").exists()
    assert not (dst_state / "app_files").exists()

    rcon = sqlite3.connect(dst_state / "boards.db")
    row = rcon.execute("SELECT title FROM tickets WHERE id='t1'").fetchone()
    rcon.close()
    assert row == ("hello cluster",)


def test_file_bucket_manifest_diff_and_transfer(tmp_path, monkeypatch):
    src_root = tmp_path / "src"
    _, src_state, _ = _patch_cluster_dirs(monkeypatch, src_root, "mac")
    (src_state / "inbox").mkdir(parents=True)
    (src_state / "inbox" / "photo.jpg").write_bytes(b"JPEGDATA")
    (src_state / "app_images").mkdir(parents=True)
    (src_state / "app_images" / "a.png").write_bytes(b"PNGDATA")

    local_m = cluster.file_manifest()
    assert set(local_m) == {"inbox/photo.jpg", "app_images/a.png"}
    missing = cluster.diff_manifest(local_m, {"app_images/a.png": local_m["app_images/a.png"]})
    assert missing == ["inbox/photo.jpg"]

    chunks = cluster.pack_files(missing)
    assert len(chunks) == 1

    dst_root = tmp_path / "dst"
    _, dst_state, _ = _patch_cluster_dirs(monkeypatch, dst_root, "andijon")
    count = cluster.unpack_files(chunks[0])
    assert count == 1
    assert (dst_state / "inbox" / "photo.jpg").read_bytes() == b"JPEGDATA"
    assert not (dst_state / "app_images" / "a.png").exists()


def test_verify_bearer_constant_time(monkeypatch):
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "top-secret-token")
    assert cluster.verify_bearer("Bearer top-secret-token") is True
    assert cluster.verify_bearer("Bearer wrong") is False
    assert cluster.verify_bearer("Basic top-secret-token") is False
    monkeypatch.delenv("JARVIS_CLUSTER_TOKEN")
    assert cluster.verify_bearer("Bearer top-secret-token") is False


def test_node_agent_endpoints_and_split_brain_yield(tmp_path, monkeypatch, no_supervisor):
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
    no_supervisor()
    root = tmp_path / "agent"
    _, state_dir, _ = _patch_cluster_dirs(monkeypatch, root, "andijon")
    monkeypatch.setattr(node_agent, "STATE", state_dir)

    running = {"active": False, "stopped": 0}
    ops = node_agent.ClusterOps(
        node_name="andijon",
        started_at=1000.0,
        now=lambda: 1200.0,
        is_jarvis_running=lambda: running["active"],
        start_jarvis=lambda: running.update({"active": True}) or True,
        stop_jarvis=lambda: running.update({"active": False, "stopped": running["stopped"] + 1}),
        check_internet=AsyncMock(return_value=True),
    )
    app = node_agent.build_app(ops)
    with TestClient(app) as client:
        headers = {"Authorization": "Bearer cluster-tok"}

        h = client.get("/health")
        assert h.status_code == 200 and h.json()["node"] == "andijon"
        assert client.get("/cluster/status").status_code == 401

        hb = client.post("/cluster/heartbeat", json={"holder": "mac", "tier": 1, "seq": 1}, headers=headers)
        assert hb.status_code == 200 and hb.json()["need_yield"] is False

        (state_dir / "note.txt").write_text("from-mac")
        blob, _ = state_sync.pack_state(cluster.NODE_NAME, cluster.tier_of(), seq=42, state_ts=1200.0)
        (state_dir / "note.txt").unlink()
        sr = client.post("/cluster/sync", content=blob, headers={**headers, "X-Cluster-Holder": "mac"})
        assert sr.status_code == 200 and sr.json()["seq"] == 42
        assert (state_dir / "note.txt").read_text() == "from-mac"

        running["active"] = True
        hb2 = client.post("/cluster/heartbeat", json={"holder": "mac", "tier": 1, "seq": 2}, headers=headers)
        assert hb2.json()["need_yield"] is True
        assert client.post("/cluster/sync", content=blob, headers={**headers, "X-Cluster-Holder": "mac"}).status_code == 409

        yr = client.post("/cluster/yield", json={"requester": "mac", "tier": 1}, headers=headers)
        assert yr.status_code == 200
        assert yr.json()["was_active"] is True
        assert running["active"] is False and running["stopped"] == 1


def test_supervisor_3_tier_promotion_and_stagger(tmp_path, monkeypatch):
    async def _run():
        monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
        monkeypatch.setattr(node_agent, "BOOT_GRACE", 90)
        monkeypatch.setattr(node_agent, "NAMANGAN_EXTRA_WAIT", 45)
        root = tmp_path / "sup"
        _, state_dir, _ = _patch_cluster_dirs(monkeypatch, root, "andijon")
        monkeypatch.setattr(node_agent, "STATE", state_dir)

        clock = {"t": 100.0}
        started = {"andijon": 0, "namangan": 0}
        yielded = []

        cluster.save_lease(cluster.default_lease())
        sess = {"ok": False}
        and_ops = node_agent.ClusterOps(
            node_name="andijon",
            started_at=100.0,
            now=lambda: clock["t"],
            is_jarvis_running=lambda: False,
            start_jarvis=lambda: started.update({"andijon": started["andijon"] + 1}) or True,
            check_internet=AsyncMock(return_value=True),
            has_session=lambda: sess["ok"],
            fetch_peer_status=AsyncMock(return_value={"jarvis_running": True, "active_holder": "namangan", "ages": {"mac": 200.0}}),
            yield_and_pull_peer=AsyncMock(side_effect=lambda u: yielded.append(u) or True),
        )
        assert await node_agent.supervisor_tick(and_ops) == "boot-grace"

        lease = cluster.load_lease()
        lease["last_seen"]["mac"] = 150.0
        cluster.save_lease(lease)
        clock["t"] = 200.0
        assert await node_agent.supervisor_tick(and_ops) == "wait-mac"

        clock["t"] = 300.0
        assert await node_agent.supervisor_tick(and_ops) == "missing-session"
        sess["ok"] = True
        assert await node_agent.supervisor_tick(and_ops) == "promoted"
        assert started["andijon"] == 1
        assert len(yielded) == 1

        _patch_cluster_dirs(monkeypatch, tmp_path / "nam", "namangan")
        cluster.save_lease({
            **cluster.default_lease(),
            "last_seen": {"mac": 150.0, "andijon": 0.0, "namangan": 0.0},
        })
        clock["t"] = 290.0
        nam_ops = node_agent.ClusterOps(
            node_name="namangan",
            started_at=100.0,
            now=lambda: clock["t"],
            is_jarvis_running=lambda: False,
            start_jarvis=lambda: started.update({"namangan": started["namangan"] + 1}) or True,
            check_internet=AsyncMock(return_value=True),
            has_session=lambda: True,
            fetch_peer_status=AsyncMock(return_value=None),
        )
        assert await node_agent.supervisor_tick(nam_ops) == "wait-mac"

        clock["t"] = 350.0
        assert await node_agent.supervisor_tick(nam_ops) == "promoted"
        assert started["namangan"] == 1

    asyncio.run(_run())


def test_acquire_before_start_yields_standby_and_recovers_state(tmp_path, monkeypatch):
    async def _run():
        monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
        monkeypatch.setattr(cluster, "node_urls", lambda: {"andijon": "http://andijon.test"})
        monkeypatch.setattr(cluster, "check_internet", AsyncMock(return_value=True))

        mac_root = tmp_path / "mac"
        _patch_cluster_dirs(monkeypatch, mac_root, "mac")

        remote_blob_dir = tmp_path / "remote_src"
        _, rstate, _ = _patch_cluster_dirs(monkeypatch, remote_blob_dir, "andijon")
        (rstate / "offline_note.txt").write_text("created-on-andijon")
        remote_blob, _ = state_sync.pack_state(cluster.NODE_NAME, cluster.tier_of(), seq=99, state_ts=5000.0)

        _, mac_state, _ = _patch_cluster_dirs(monkeypatch, mac_root, "mac")
        yielded_reqs = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/cluster/status":
                return httpx.Response(200, json={
                    "jarvis_running": True, "active_holder": "andijon",
                    "server_authored_ts": 5000.0, "state_seq": 99,
                })
            if request.url.path == "/cluster/yield":
                yielded_reqs.append(json.loads(request.content))
                return httpx.Response(200, json={"ok": True, "was_active": True, "server_authored_ts": 5000.0, "state_seq": 99})
            if request.url.path == "/cluster/state":
                return httpx.Response(200, content=remote_blob)
            if request.url.path == "/cluster/files/manifest":
                return httpx.Response(200, json={"files": {}})
            if request.url.path == "/cluster/heartbeat":
                return httpx.Response(200, json={"ok": True, "need_yield": False})
            if request.url.path == "/cluster/sync":
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        real_async_client = httpx.AsyncClient
        monkeypatch.setattr(cluster.httpx, "AsyncClient", lambda **kw: real_async_client(transport=transport, **kw))

        recovered = await cluster.acquire_before_start()
        assert recovered == "andijon"
        assert yielded_reqs and yielded_reqs[0]["requester"] == "mac"
        assert (mac_state / "offline_note.txt").read_text() == "created-on-andijon"

    asyncio.run(_run())


def test_ask_server_tool_and_mac_offline_guards(monkeypatch):
    async def _run():
        monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
        monkeypatch.setattr(cluster, "node_urls", lambda: {"andijon": "http://andijon.test"})

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/ask"
            return httpx.Response(200, json={"ok": True, "node": "andijon", "answer": "GPU at 3% util, 800G free."})

        real_async_client = httpx.AsyncClient
        monkeypatch.setattr(cluster.httpx, "AsyncClient", lambda **kw: real_async_client(transport=httpx.MockTransport(handler), **kw))

        res = await cluster.ask_server("andijon", "How is the GPU and disk?")
        assert "GPU at 3%" in res
        assert "Unknown server" in await cluster.ask_server("unknown-box", "hi")

        monkeypatch.setattr(tools, "IS_MAC", False)
        monkeypatch.setattr(tools, "NODE_NAME", "andijon")
        srv = tools.make_server("Telegram")
        with pytest.raises(RuntimeError, match="Mac is currently offline"):
            await tools.take_screenshot("")

        lock_fn = srv._tool_manager._tools["lock_mac"].fn
        assert "Mac is currently offline (Jarvis is running on andijon)" in await lock_fn()
        guard_fn = srv._tool_manager._tools["mac_guard"].fn
        assert "Mac is currently offline" in await guard_fn("status")
        ask_fn = srv._tool_manager._tools["ask_server"].fn
        assert "GPU at 3%" in await ask_fn("andijon", "status")

    asyncio.run(_run())


def test_ramguard_linux_meminfo(monkeypatch):
    sample = (
        "MemTotal:       32768000 kB\n"
        "MemFree:         2048000 kB\n"
        "MemAvailable:   16384000 kB\n"
        "SwapTotal:       8192000 kB\n"
        "SwapFree:        6144000 kB\n"
    )
    parsed = ramguard._linux_meminfo(sample)
    assert parsed["MemTotal"] == 32768000
    assert parsed["MemAvailable"] == 16384000

    monkeypatch.setattr(ramguard.sys, "platform", "linux")
    monkeypatch.setattr(ramguard, "_linux_meminfo", lambda meminfo=None: parsed)
    snap = ramguard.snapshot([])
    assert snap["available_mb"] == 16000
    assert snap["swap_total_mb"] == 8000.0
    assert snap["swap_used_mb"] == 2000.0
    assert snap["free_pct"] == 50
    assert snap["level"] == ramguard.NORMAL


def test_appserver_linux_image_upload_and_mac_offline(tmp_path, monkeypatch):
    monkeypatch.setattr(appserver, "IMAGES", tmp_path / "imgs")
    monkeypatch.setattr(appserver, "FILES", tmp_path / "files")
    monkeypatch.setattr(appserver, "IS_MAC", False)
    monkeypatch.setattr(appserver, "NODE_NAME", "namangan")
    monkeypatch.setattr(appserver.shutil, "which", lambda cmd: None)
    monkeypatch.setattr(appserver, "_mac_session", AsyncMock(return_value=True))

    name = appserver.save_upload(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    assert name is not None and name.endswith(".png")
    assert (tmp_path / "imgs" / name).exists()

    res = asyncio.run(appserver.mac_screen(SimpleNamespace()))
    assert res.status_code == 503
    assert b"namangan" in res.body


def test_runner_ignores_foreign_host_workers(tmp_path, monkeypatch):
    async def _run():
        wf = tmp_path / "workers.json"
        # Foreign PID looks alive locally (PID 1), but belongs to host="andijon", not "mac"
        wf.write_text(json.dumps({"Jarvis:t1": {"pid": 1, "host": "andijon", "log": str(tmp_path / "w.log")}}))
        monkeypatch.setattr(runner, "WORKERS", wf)
        monkeypatch.setattr(runner, "NODE_NAME", "mac")
        monkeypatch.setattr(runner, "_pid_alive", lambda pid: True)
        monkeypatch.setattr(runner, "_has_result", lambda p: False)
        monkeypatch.setattr(runner, "_poll_for_recover", AsyncMock(return_value={"known": False}))

        fake_ticket = SimpleNamespace(ref="Jarvis:t1", project="Jarvis")
        monkeypatch.setattr(board, "with_jarvis", AsyncMock(return_value=[fake_ticket]))

        r = runner.Runner(lambda m: None)
        writes = []

        async def fake_write(card, **kw):
            writes.append((card.ref, kw))
            return True

        monkeypatch.setattr(r, "_write", fake_write)
        monkeypatch.setattr(r, "_adopt", lambda t, w: (_ for _ in ()).throw(AssertionError("should not adopt foreign PID")))

        await r._recover()
        assert len(writes) == 1
        assert writes[0][0] == "Jarvis:t1"
        assert writes[0][1]["jarvis"] == "Queued"

    asyncio.run(_run())


def test_runner_adopts_worker_when_its_node_is_unreachable(tmp_path, monkeypatch):
    async def _run():
        wf = tmp_path / "workers.json"
        # Foreign PID looks alive locally (PID 1), but belongs to host="andijon", not "mac"
        wf.write_text(json.dumps({"Jarvis:t1": {"pid": 1, "host": "andijon", "log": str(tmp_path / "w.log")}}))
        monkeypatch.setattr(runner, "WORKERS", wf)
        monkeypatch.setattr(runner, "NODE_NAME", "mac")
        monkeypatch.setattr(runner, "_pid_alive", lambda pid: True)
        monkeypatch.setattr(runner, "_has_result", lambda p: False)
        monkeypatch.setattr(runner, "_poll_for_recover", AsyncMock(side_effect=OSError("HTTP 502")))

        fake_ticket = SimpleNamespace(ref="Jarvis:t1", project="Jarvis")
        monkeypatch.setattr(board, "with_jarvis", AsyncMock(return_value=[fake_ticket]))

        r = runner.Runner(lambda m: None)
        writes = []

        async def fake_write(card, **kw):
            writes.append((card.ref, kw))
            return True

        monkeypatch.setattr(r, "_write", fake_write)
        adopted = []
        monkeypatch.setattr(r, "_adopt", lambda t, w: adopted.append(t.ref))

        await r._recover()
        assert adopted == ["Jarvis:t1"]
        assert writes == []          # unreachable is not gone: no re-queue, no second worker

    asyncio.run(_run())


def test_brain_resets_missing_conversation_session(tmp_path, monkeypatch):
    async def _run():
        started_cmds = []

        class FakeStdin:
            def write(self, data: bytes):
                pass

            async def drain(self):
                pass

        class FakeStdout:
            def __init__(self, lines: list[bytes]):
                self._lines = iter(lines)

            async def readline(self) -> bytes:
                return next(self._lines, b"")

        class FakeProc:
            def __init__(self, lines: list[bytes]):
                self.stdin = FakeStdin()
                self.stdout = FakeStdout(lines)
                self.returncode = None

            async def wait(self):
                self.returncode = 0
                return 0

            def terminate(self):
                self.returncode = 0

        async def fake_exec(*cmd, **kw):
            started_cmds.append(cmd)
            if len(started_cmds) == 1:
                return FakeProc([
                    (json.dumps({"event": "result", "result": {"status": "ERROR", "error": "conversation old-uuid not found"}}) + "\n").encode(),
                ])
            return FakeProc([
                (json.dumps({"event": "step_update", "step_update": {"conversation_id": "new-uuid-456", "text_delta": "Recovered!"}}) + "\n").encode(),
                (json.dumps({"event": "result", "result": {"status": "OK", "conversation_id": "new-uuid-456"}}) + "\n").encode(),
            ])

        monkeypatch.setattr("core.brain.JARVIS_ENGINE", "antigravity")
        monkeypatch.setattr("core.brain.coremem.text", lambda: "")
        monkeypatch.setattr("core.brain.coremem.version", lambda: 0)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

        brain = Brain("chat", "Prompt")
        brain.session_id = "old-uuid"
        chunks = [c async for c in brain._ask("hi there")]
        assert "".join(chunks) == "Recovered!"
        assert brain.session_id == "new-uuid-456"
        assert "--conversation" in started_cmds[0]
        assert "--conversation" not in started_cmds[1]

    asyncio.run(_run())


def test_mint_load_env_overrides_stale_var(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_2FA_PASSWORD", "stale-old-pw")
    env_file = tmp_path / ".env"
    env_file.write_text("TG_2FA_PASSWORD=fresh-new-pw\n")
    mint_node_sessions.load_env(env_file)
    assert os.environ["TG_2FA_PASSWORD"] == "fresh-new-pw"


def test_sync_files_to_bounds_chunks(tmp_path, monkeypatch):
    async def _run():
        src_root = tmp_path / "src"
        _, src_state, _ = _patch_cluster_dirs(monkeypatch, src_root, "mac")
        inbox = src_state / "inbox"
        inbox.mkdir(parents=True)
        for i in range(4):
            (inbox / f"f{i}.bin").write_bytes(b"A" * 20)

        uploads = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/cluster/files/manifest":
                return httpx.Response(200, json={"files": {}})
            if request.url.path == "/cluster/files/upload":
                uploads.append(len(request.content))
                return httpx.Response(200, json={"ok": True, "count": 1})
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            sent = await cluster.sync_files_to(c, "http://peer.test", {}, max_chunks=2, chunk_bytes=10)
        assert sent == 2
        assert len(uploads) == 2

    asyncio.run(_run())


def test_memory_and_app_release_move_to_bucket_sync(tmp_path, monkeypatch):
    src_root = tmp_path / "src"
    _, src_state, _ = _patch_cluster_dirs(monkeypatch, src_root, "mac")
    (src_state / "memory").mkdir(parents=True)
    (src_state / "memory" / "items.jsonl").write_text('{"x": 1}\n')
    (src_state / "app_release").mkdir(parents=True)
    (src_state / "app_release" / "app.apk").write_bytes(b"APKBYTES")
    (src_state / "boards_note.txt").write_text("hot")

    blob, _ = state_sync.pack_state(cluster.NODE_NAME, cluster.tier_of(), seq=1, state_ts=100.0)
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
        names = set(tf.getnames())
    assert "state/boards_note.txt" in names
    assert "state/memory/items.jsonl" not in names
    assert "state/app_release/app.apk" not in names

    manifest = cluster.file_manifest()
    assert "memory/items.jsonl" in manifest
    assert "app_release/app.apk" in manifest


def test_slow_heartbeat_http_does_not_trigger_false_sleep_jump(tmp_path, monkeypatch):
    async def _run():
        monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
        monkeypatch.setattr(cluster, "node_urls", lambda: {"andijon": "http://andijon.test"})
        monkeypatch.setattr(cluster, "HEARTBEAT_EVERY", 0)
        monkeypatch.setattr(cluster, "SLEEP_CHECK_EVERY", 0.01)
        _patch_cluster_dirs(monkeypatch, tmp_path / "mac", "mac")

        fake_clock = {"t": 1000.0}
        monkeypatch.setattr(cluster.time, "time", lambda: fake_clock["t"])

        async def _fast_sleep(dt):
            fake_clock["t"] += 0.01

        monkeypatch.setattr(cluster.asyncio, "sleep", _fast_sleep)

        push_calls = 0
        lost = []

        async def _slow_push(*a, **kw):
            nonlocal push_calls
            push_calls += 1
            # Simulate a 60s network call during heartbeat: must NOT count as OS sleep!
            fake_clock["t"] += 60.0
            if push_calls >= 2:
                raise asyncio.CancelledError()
            return {"ok": True, "need_yield": False}

        monkeypatch.setattr(cluster, "push_heartbeat", _slow_push)
        monkeypatch.setattr(cluster, "_state_sync_loop", AsyncMock())   # only the heartbeats are tested here
        monkeypatch.setattr(cluster, "_file_sync_loop", AsyncMock())

        async def _on_lost(why: str):
            lost.append(why)

        try:
            await cluster.heartbeat_loop(_on_lost)
        except asyncio.CancelledError:
            pass

        assert push_calls >= 2
        assert lost == []

    asyncio.run(_run())


def test_node_agent_ask_timeout_returns_clean_error(monkeypatch):
    async def _run():
        monkeypatch.setattr(node_agent, "ASK_TIMEOUT", 0.05)
        monkeypatch.setattr(node_agent, "collect_telemetry", AsyncMock(return_value={"node": "namangan"}))
        monkeypatch.setattr(node_agent, "_find_cli_binary", lambda: ("agy", "/usr/bin/agy"))

        class SlowProc:
            def __init__(self):
                self.killed = False
                self.returncode = None

            async def communicate(self):
                await asyncio.sleep(5)
                return b"", b""

            def kill(self):
                self.killed = True

        proc = SlowProc()
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
        res = await node_agent.answer_question("status?")
        assert res["ok"] is False
        assert "timed out" in res["error"].lower()
        assert proc.killed is True

    asyncio.run(_run())


def test_heartbeat_loop_ignores_reclaim_from_lower_tier_peer(tmp_path, monkeypatch):
    async def _run():
        monkeypatch.setenv("JARVIS_CLUSTER_NODES", "satira,madaniyat,namangan,andijon")
        monkeypatch.setenv("JARVIS_PRIMARY", "satira")
        monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
        monkeypatch.setattr(cluster, "node_urls", lambda: {
            "satira": "http://satira.test",
            "madaniyat": "http://madaniyat.test",
            "namangan": "http://namangan.test",
        })
        monkeypatch.setattr(cluster, "HEARTBEAT_EVERY", 0)
        monkeypatch.setattr(cluster, "SLEEP_CHECK_EVERY", 0.01)
        monkeypatch.setattr(cluster, "_state_sync_loop", AsyncMock())
        monkeypatch.setattr(cluster, "_file_sync_loop", AsyncMock())
        _patch_cluster_dirs(monkeypatch, tmp_path / "mad", "madaniyat")

        calls = []
        hb_count = 0

        async def fake_push(client, base_url, seq, state_ts):
            nonlocal hb_count
            calls.append(base_url)
            if base_url == "http://namangan.test":
                hb_count += 1
                if hb_count >= 2:
                    raise asyncio.CancelledError()
                # Bogus reclaim from a lower-priority peer (tier 3 > tier 2) must be ignored
                return {"ok": True, "need_yield": True, "reclaim": True, "active_holder": "satira"}
            return {"ok": True, "need_yield": False}

        monkeypatch.setattr(cluster, "push_heartbeat", fake_push)
        lost = []

        async def on_lost(why: str):
            lost.append(why)

        try:
            await cluster.heartbeat_loop(on_lost)
        except asyncio.CancelledError:
            pass

        assert lost == []
        assert "http://namangan.test" in calls

    asyncio.run(_run())


def test_hand_back_sets_yield_until_cooldown(tmp_path, monkeypatch):
    async def _run():
        monkeypatch.setenv("JARVIS_PRIMARY", "satira")
        monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
        monkeypatch.setattr(cluster, "node_urls", lambda: {
            "satira": "http://satira.test",
            "madaniyat": "http://madaniyat.test",
        })
        _, state_dir, _ = _patch_cluster_dirs(monkeypatch, tmp_path / "mad", "madaniyat")
        (state_dir / "note.txt").write_text("from-mad")
        cluster.save_lease({**cluster.default_lease(), "active_holder": "madaniyat"})

        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/cluster/files/manifest":
                return httpx.Response(200, json={"files": {}})
            return httpx.Response(200, json={"ok": True, "need_yield": False})

        before = time.time()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            ok = await cluster.hand_back(c, "satira", "http://satira.test", seq=10)
        assert ok is True
        lease = cluster.load_lease()
        assert lease["yield_until"] >= before + cluster.YIELD_HOLD - 1
        assert lease["active_holder"] == "satira"

    asyncio.run(_run())


def test_check_internet_requires_dns_resolution(monkeypatch):
    async def _run():
        hosts_tried = []

        async def fake_open(host, port):
            hosts_tried.append((host, port))
            raise OSError("[Errno -2] Name or service not known")

        monkeypatch.setattr(cluster.asyncio, "open_connection", fake_open)
        assert await cluster.check_internet(timeout=0.5) is False
        assert all(not h.replace(".", "").isdigit() for h, _ in hosts_tried)

    asyncio.run(_run())


def test_startup_online_message_never_alerts_on_standby_even_with_recovered_from(monkeypatch):
    monkeypatch.setenv("JARVIS_CLUSTER_NODES", "satira,madaniyat,namangan,andijon")
    monkeypatch.setenv("JARVIS_PRIMARY", "satira")
    monkeypatch.setattr(cluster, "node_urls", lambda: {
        "satira": "http://satira.test",
        "madaniyat": "http://madaniyat.test",
    })
    assert cluster.startup_online_message("madaniyat", "satira", recovered_from="satira") is None
    assert cluster.startup_online_message("madaniyat", "satira", recovered_from="") is None
    assert "back on Satira" in (cluster.startup_online_message("satira", "satira", recovered_from="madaniyat") or "")
    assert "Jarvis is back on Satira. " in (cluster.startup_online_message("satira", "satira", recovered_from="") or "")


def test_node_agent_follow_dev_pulls_clean_checkout(tmp_path, monkeypatch, no_supervisor):
    import subprocess

    def _git(repo: Path, *args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()

    seed = tmp_path / "seed"
    (seed / "core").mkdir(parents=True)
    _git(tmp_path, "init", "-q", "-b", "dev", str(seed))
    _git(seed, "config", "user.email", "t@t"), _git(seed, "config", "user.name", "t")
    (seed / "core" / "cluster.py").write_text("v = 1\n")
    _git(seed, "add", "-A"), _git(seed, "commit", "-qm", "init")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))

    dev_dir = tmp_path / "dev"
    local_repo = dev_dir / "side_project" / "projects" / "jarvis"
    local_repo.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", "-b", "dev", str(origin), str(local_repo))
    _git(local_repo, "config", "user.email", "t@t"), _git(local_repo, "config", "user.name", "t")

    # Advance origin/dev with a runtime file change
    (seed / "core" / "cluster.py").write_text("v = 2\n")
    _git(seed, "add", "-A"), _git(seed, "commit", "-qm", "fix failover")
    _git(seed, "push", "-q", str(origin), "dev")

    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
    _, state_dir, _ = _patch_cluster_dirs(monkeypatch, local_repo, "madaniyat")
    monkeypatch.setattr(node_agent, "HERE", local_repo)
    monkeypatch.setattr(node_agent, "DEV", dev_dir)
    monkeypatch.setattr(node_agent, "STATE", state_dir)
    monkeypatch.setattr(node_agent, "REMOTE_WORKERS", state_dir / "remote_workers.json")
    monkeypatch.setattr(node_agent.gitsync, "DEV", dev_dir)
    monkeypatch.setattr(node_agent.gitsync, "github_remote_url", lambda repo: "https://github.com/Sanjarbek17/jarvis.git")
    no_supervisor()

    restarts = []
    ops = node_agent.ClusterOps(
        node_name="madaniyat",
        is_jarvis_running=lambda: False,
        check_internet=AsyncMock(return_value=True),
        restart_node_agent=lambda: restarts.append(True),
    )
    with TestClient(node_agent.build_app(ops)) as client:
        r = client.post("/cluster/follow_dev", json={"folders": ["side_project/projects/jarvis"]},
                        headers={"Authorization": "Bearer cluster-tok"})
        assert r.status_code == 200
        body = r.json()
        assert body["repos"] == {"side_project/projects/jarvis": "pulled"}
        assert body["restart_scheduled"] is True
        assert (local_repo / "core" / "cluster.py").read_text() == "v = 2\n"


def _msg(**kw):
    n = cluster.primary_node()
    return cluster.startup_online_message(n, n, **kw)


def test_online_message_says_why_it_restarted(tmp_path):
    f = tmp_path / "reason"
    assert cluster.take_restart_reason(f) == ""
    cluster.note_restart_reason("loading new code (abc12345)", f)
    reason = cluster.take_restart_reason(f)
    assert reason == "loading new code (abc12345)" and not f.exists()
    node = cluster.primary_node().capitalize()
    # new code, no plain note written
    m = _msg(restart_reason=reason, changes=([], 2))
    assert m == f"🟢 Jarvis is back on {node}. I restarted to load a few internal fixes."
    # one change with a plain note
    m = _msg(restart_reason=reason, changes=(["project lists are laid out more clearly"], 0))
    assert m.endswith("I restarted to load a change: project lists are laid out more clearly.")
    # several changes
    m = _msg(restart_reason=reason, changes=(["project lists are laid out more clearly", "my restarts are safer"], 1))
    assert m.endswith("I restarted to load 2 changes: project lists are laid out more clearly and my restarts "
                      "are safer and some internal fixes.")
    m = _msg(changes=(["a", "b", "c", "d"], 0))
    assert "4 changes: a, b and 2 more." in m
    # new code but git said nothing
    assert _msg(restart_reason=reason).endswith("I restarted to load updated code.")
    # lost internet, crash/unknown, server move
    assert _msg(restart_reason="the internet was lost").endswith("because the internet connection was lost.")
    assert "don't know why" in _msg() and "crashed" in _msg()
    assert "script" not in _msg(restart_reason="restart_namangan.py failed on x")
    m = _msg(recovered_from="madaniyat", changes=(["my restarts are safer"], 0))
    assert f"back on {node}, with everything carried over from Madaniyat. I restarted to load a change" in m
    for text in (m, _msg(restart_reason=reason, changes=([], 2)), _msg()):
        assert "abc12345" not in text and "(ticket" not in text and ".py" not in text


def test_changes_since_last_start_uses_only_written_notes(tmp_path):
    import subprocess
    def g(*a): return subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True, text=True).stdout
    g("init", "-q", "-b", "dev"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
    (tmp_path / "a").write_text("1"); g("add", "-A"); g("commit", "-qm", "first")
    mark = tmp_path / "mark"
    assert cluster.changes_since_last_start(tmp_path, mark) == ([], 0)
    (tmp_path / "a").write_text("2")
    g("commit", "-qam", "Keep the host bracket in project list lines (ticket c70a5f70)\n\nRestart-note: project lists are laid out more clearly.")
    (tmp_path / "a").write_text("3"); g("commit", "-qam", "Safe restart: trust the node agent's own name")
    assert cluster.changes_since_last_start(tmp_path, mark) == (["project lists are laid out more clearly"], 1)
    assert cluster.changes_since_last_start(tmp_path, mark) == ([], 0)


def test_handled_report_removed_on_peer_after_sync(tmp_path, monkeypatch):
    """Ticket 57a19179: the holder clears a saved report once it was handled; the peer's synced copy must go too, or
    the peer sends it again when it becomes the holder. A report still saved on the holder stays on the peer."""
    _, state_s, _ = _patch_cluster_dirs(monkeypatch, tmp_path / "src", "mac")
    pend = state_s / "pending_reports"
    pend.mkdir()
    (state_s / "memory.md").write_text("x")
    (pend / "handled.json").write_text('{"report": "a"}')
    (pend / "open.json").write_text('{"report": "b"}')
    blob1, _ = state_sync.pack_state(cluster.NODE_NAME, cluster.tier_of(), seq=1, state_ts=1.0)
    (pend / "handled.json").unlink()                      # delivered on the holder: its file is cleared
    blob2, _ = state_sync.pack_state(cluster.NODE_NAME, cluster.tier_of(), seq=2, state_ts=2.0)
    (pend / "open.json").unlink()
    blob3, _ = state_sync.pack_state(cluster.NODE_NAME, cluster.tier_of(), seq=3, state_ts=3.0)    # nothing pending on the holder at all

    _, dst_state, _ = _patch_cluster_dirs(monkeypatch, tmp_path / "dst", "andijon")
    state_sync.unpack_state(blob1)
    assert sorted(p.name for p in (dst_state / "pending_reports").glob("*.json")) == ["handled.json", "open.json"]
    state_sync.unpack_state(blob2)
    assert sorted(p.name for p in (dst_state / "pending_reports").glob("*.json")) == ["open.json"]
    state_sync.unpack_state(blob3)
    assert not list((dst_state / "pending_reports").glob("*.json"))
