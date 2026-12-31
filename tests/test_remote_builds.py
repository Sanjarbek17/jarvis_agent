"""Tests for remote project build routing, SSH fallback RPC, and continuous hosting."""
import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.testclient import TestClient

from core import board, cluster, config, origin, ramguard, remote, runner, tools
from core.board import Ticket
from scripts import host_service, node_agent


def test_project_host_routing_matches_approved_plan(tmp_path, monkeypatch):
    pfile = tmp_path / "projects.json"
    pfile.write_text(json.dumps({
        "Yo'lchi": {"host": "mac"},
        "Haydovchi darslari": {"host": "mac"},
        "Instagram Channels": {"host": "mac"},
        "Code Explainer": {"host": "andijon"},
        "Jarvis App": {"host": "milliy"},
        "Jarvis": {"host": "satira"},
        "Theater": {"host": "madaniyat"},
        "School": {"host": "namangan"},
    }))
    nfile = tmp_path / "nodes.json"
    nfile.write_text(json.dumps({
        "satira": {"url": "https://node-satira.sanjarbek17.uz"},
        "madaniyat": {"url": "https://node-madaniyat.sanjarbek17.uz"},
        "milliy": {"url": "https://node-milliy.sanjarbek17.uz"},
        "namangan": {"url": "https://node-namangan.sanjarbek17.uz"},
        "andijon": {"url": "https://node-andijon.sanjarbek17.uz"},
    }))
    monkeypatch.setattr(config, "PROJECTS_FILE", pfile)
    monkeypatch.setattr(config, "_projects", {"mtime": 0.0, "version": 0})
    monkeypatch.setattr(config, "NODES_FILE", nfile)
    monkeypatch.setattr(config, "_nodes", {"mtime": 0.0})
    config.reload_nodes()
    config.reload_projects()
    assert config.project_host("Yo'lchi") == "mac"
    assert config.project_host("Haydovchi darslari") == "mac"
    assert config.project_host("Instagram Channels") == "mac"

    assert config.project_host("Code Explainer") == "andijon"
    assert config.project_host("Jarvis App") == "milliy"
    assert config.project_host("Jarvis") == "satira"
    assert config.project_host("Theater") == "madaniyat"
    assert config.project_host("School") == "namangan"


def test_project_host_and_projects_text_default_to_namangan(tmp_path, monkeypatch):
    pfile = tmp_path / "projects.json"
    pfile.write_text(json.dumps({
        "DefaultProj": {"about": "no host set", "folders": ["a/b"]},
        "BadHostProj": {"about": "invalid host", "folders": ["c/d"], "host": "mars"},
        "MacProj": {"about": "iOS app", "folders": ["e/f"], "host": "mac"},
    }))
    monkeypatch.setattr(config, "PROJECTS_FILE", pfile)
    monkeypatch.setattr(config, "_projects", {"mtime": 0.0, "version": 0})
    monkeypatch.setattr(config, "PROJECTS", {})

    assert config.project_host("DefaultProj") == "namangan"
    assert config.project_host("BadHostProj") == "namangan"
    assert config.project_host("UnknownProj") == "namangan"
    assert config.project_host("MacProj") == "mac"

    lines = config.projects_text().splitlines()
    assert lines[0].startswith("- DefaultProj [namangan]:")
    assert lines[1].startswith("- BadHostProj [namangan]:")
    assert lines[2].startswith("- MacProj [mac]:")


def test_call_node_uses_https_then_falls_back_to_ssh(monkeypatch):
    async def _run():
        monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "tok")
        monkeypatch.setattr(cluster, "node_urls", lambda: {"namangan": "https://node-namangan.sanjarbek17.uz"})

        # Case 1: HTTPS succeeds cleanly
        def ok_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True, "via": "https"})

        real_client = httpx.AsyncClient
        monkeypatch.setattr(remote.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(ok_handler), **kw))
        res1 = await remote.call_node("namangan", "GET", "/services/list")
        assert res1 == {"ok": True, "via": "https"}

        # Case 2: HTTPS times out -> SSH RPC fallback succeeds seamlessly
        def err_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timeout", request=request)

        monkeypatch.setattr(remote.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(err_handler), **kw))
        ssh_mock = AsyncMock(return_value={"ok": True, "via": "ssh"})
        monkeypatch.setattr(remote, "_ssh_rpc", ssh_mock)
        res2 = await remote.call_node("namangan", "POST", "/workers/prepare", {"ref": "t1"})
        assert res2 == {"ok": True, "via": "ssh"}
        ssh_mock.assert_awaited_once_with("namangan", "POST", "/workers/prepare", {"ref": "t1"}, timeout=30.0)

    asyncio.run(_run())


def test_ask_server_uses_ssh_fallback_when_https_times_out(monkeypatch):
    async def _run():
        monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "tok")
        monkeypatch.setattr(cluster, "node_urls", lambda: {"namangan": "https://node-namangan.sanjarbek17.uz"})
        monkeypatch.setattr(cluster, "IS_MAC", True)

        def err_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timeout", request=request)

        real_client = httpx.AsyncClient
        monkeypatch.setattr(cluster.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(err_handler), **kw))
        monkeypatch.setattr(cluster, "_ssh_ask_fallback", AsyncMock(return_value={"ok": True, "answer": "via-ssh-ok"}))

        ans = await cluster.ask_server("namangan", "disk usage?")
        assert ans == "via-ssh-ok"

    asyncio.run(_run())


def test_host_service_port_allocation_and_vhost(tmp_path, monkeypatch):
    hosted = tmp_path / "hosted"
    monkeypatch.setattr(host_service, "HOSTED_DIR", hosted)
    monkeypatch.setattr(host_service, "CONF_DIR", hosted / "conf.d")
    monkeypatch.setattr(host_service, "LOG_DIR", hosted / "logs")
    monkeypatch.setattr(host_service, "PROXY_CONF_DIR", tmp_path / "cfg")
    monkeypatch.setattr(host_service, "PROXY_CONF", tmp_path / "cfg" / "nginx.conf")
    monkeypatch.setattr(host_service, "UNIT_DIR", tmp_path / "units")
    monkeypatch.setattr(host_service, "REGISTRY", tmp_path / "hosted_services.json")
    monkeypatch.setattr(host_service, "_port_in_use", lambda p: False)
    monkeypatch.setattr(host_service, "_probe_local", lambda port, health_path="/health": (True, 200))
    public = {"live": True, "reason": ""}
    monkeypatch.setattr(host_service, "check_public", lambda *a, **k: public)

    def fake_run(cmd, **kw):
        if cmd[:3] == ["systemctl", "--user", "is-active"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="active\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(host_service.subprocess, "run", fake_run)

    monkeypatch.setattr(host_service, "tailscale_ip", lambda: "100.64.0.9")
    dns_calls = []
    monkeypatch.setattr(host_service, "ensure_dns", lambda d: dns_calls.append(d) or {"ok": True})
    monkeypatch.setattr(host_service, "check_tailscale", lambda *a, **k: public)

    cwd = tmp_path / "app"
    cwd.mkdir()
    info = host_service.start_service(
        "school-preview",
        cwd=str(cwd),
        cmd="python -m http.server $PORT",
        project="School",
        description="School API",
    )
    assert info["slug"] == "school-preview"
    assert 8900 <= info["port"] <= 8999
    # default: Tailscale address, no subdomain, no DNS record
    assert info["url"] == f"http://100.64.0.9:{info['port'] + 100}"
    assert info["domain"] == "" and dns_calls == []
    assert info["active"] is True and info["healthy"] is True
    vhost = (hosted / "conf.d" / "school-preview.conf").read_text()
    assert f"listen 100.64.0.9:{info['port'] + 100};" in vhost
    assert "sanjarbek17.uz" not in vhost and "listen 0.0.0.0" not in vhost
    assert f"proxy_pass http://127.0.0.1:{info['port']};" in vhost

    # a Tailscale address that doesn't answer is never reported healthy
    public.update(live=False, reason="nothing answers")
    info = host_service.start_service("school-preview", cwd=str(cwd), cmd="python -m http.server $PORT", project="School")
    assert info["local_healthy"] is True and info["healthy"] is False and "NOT reachable" in info["problem"]
    public.update(live=True, reason="")

    # --public (Sanjar asked) adds the subdomain; it then stays on later restarts
    info = host_service.start_service("school-preview", cwd=str(cwd), cmd="x", project="School", public=True)
    assert info["url"].startswith("http://100.64.0.9:") and info["domain"] == "school-preview.sanjarbek17.uz"
    assert dns_calls == ["school-preview.sanjarbek17.uz"]
    info = host_service.start_service("school-preview", cwd=str(cwd), cmd="x", project="School")
    assert info["domain"] == "school-preview.sanjarbek17.uz"
    vhost = (hosted / "conf.d" / "school-preview.conf").read_text()
    assert "server_name school-preview.sanjarbek17.uz;" in vhost
    assert "Upgrade $http_upgrade" in vhost

    items = host_service.list_services()
    assert len(items) == 1 and items[0]["slug"] == "school-preview"

    host_service.stop_service("school-preview")
    assert not (hosted / "conf.d" / "school-preview.conf").exists()


def test_node_agent_worker_and_service_endpoints_and_rpc(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
    monkeypatch.setattr(node_agent, "supervisor_tick", AsyncMock(return_value="off"))   # never asks the real nodes
    monkeypatch.setattr(node_agent, "DEV", tmp_path / "dev")
    monkeypatch.setattr(node_agent, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(node_agent, "SHOTS", tmp_path / "shots")
    monkeypatch.setattr(node_agent, "REMOTE_WORKERS", tmp_path / "remote_workers.json")
    monkeypatch.setattr(node_agent, "_find_cli_binary", lambda: ("agy", str(tmp_path / "agy")))
    (tmp_path / "dev" / "my_web").mkdir(parents=True)
    (tmp_path / "agy").write_text("#!/bin/sh\n")

    class FakePopen:
        def __init__(self, cmd, cwd=None, env=None, stdout=None, **kw):
            self.pid = 424242
            stdout.write(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Built ok"}}).encode() + b"\n")
            stdout.flush()

    monkeypatch.setattr(node_agent.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(node_agent, "_remote_pid_alive", lambda pid: False)

    shot_dir = tmp_path / "shots" / "abc123"
    shot_dir.mkdir(parents=True)
    (shot_dir / "home.png").write_bytes(b"\x89PNGDATA")

    ops = node_agent.ClusterOps(node_name="andijon", is_jarvis_running=lambda: False)
    with TestClient(node_agent.build_app(ops)) as client:
        h = {"Authorization": "Bearer cluster-tok"}
        p = client.post("/workers/prepare", json={"ref": "abc123", "folders": ["my_web"]}, headers=h)
        assert p.status_code == 200 and p.json()["ok"] is True

        s = client.post("/workers/start", json={"project": "Game", "ref": "abc123", "cwd": p.json()["dirs"][0], "prompt": "hi"}, headers=h)
        assert s.status_code == 200 and s.json()["pid"] == 424242

        st = client.get("/workers/status/abc123?offset=0", headers=h)
        assert st.status_code == 200
        body = st.json()
        assert body["known"] is True and body["alive"] is False
        assert "Built ok" in body["chunk"]
        assert body["shots"] == ["home.png"]

        shot_resp = client.get("/workers/shot/abc123/home.png", headers=h)
        assert shot_resp.status_code == 200 and shot_resp.content == b"\x89PNGDATA"

    # Also test in-process SSH RPC dispatcher directly
    rpc_st = asyncio.run(node_agent.rpc_cli("GET", "/workers/status/abc123?offset=0", b""))
    assert rpc_st["shots"] == ["home.png"]
    rpc_shot = asyncio.run(node_agent.rpc_cli("GET", "/workers/shot/abc123/home.png", b""))
    assert rpc_shot["ok"] is True and "b64" in rpc_shot


def test_node_agent_services_start_passes_public_flag(monkeypatch):
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
    monkeypatch.setattr(node_agent, "supervisor_tick", AsyncMock(return_value="off"))   # never asks the real nodes
    calls = []

    def fake_start(slug, **kw):
        calls.append((slug, kw))
        return {"slug": slug}

    monkeypatch.setattr(node_agent.host_service, "start_service", fake_start)
    ops = node_agent.ClusterOps(node_name="andijon", is_jarvis_running=lambda: False)
    with TestClient(node_agent.build_app(ops)) as client:
        h = {"Authorization": "Bearer cluster-tok"}
        assert client.post("/services/start", json={"slug": "a", "public": True}, headers=h).status_code == 200
        assert client.post("/services/start", json={"slug": "b"}, headers=h).status_code == 200
    body = json.dumps({"slug": "c", "public": True}).encode()
    asyncio.run(node_agent.rpc_cli("POST", "/services/start", body))
    assert [(s, kw["public"]) for s, kw in calls] == [("a", True), ("b", False), ("c", True)]


def test_runner_executes_remote_worker_and_skips_mac_ramguard(tmp_path, monkeypatch):
    async def _run():
        monkeypatch.setattr(runner, "LOGS", tmp_path / "logs")
        monkeypatch.setattr(runner, "SHOTS", tmp_path / "shots")
        (tmp_path / "logs").mkdir()
        (tmp_path / "shots").mkdir()

        monkeypatch.setattr(runner, "NODE_NAME", "mac")
        monkeypatch.setattr(runner, "IS_MAC", True)
        monkeypatch.setattr(runner, "project_host", lambda p: "namangan" if p == "Taxi App" else "mac")
        monkeypatch.setattr(board, "project_host", lambda p: "namangan" if p == "Taxi App" else "mac")
        monkeypatch.setattr(runner, "PROJECTS", {"Taxi App": {"folders": ["side_project/taxi_app"], "host": "namangan"}})
        monkeypatch.setattr(runner, "project_stopped", lambda p: "")   # the real projects.json may have Taxi App stopped

        # Even if Mac RAM is exhausted, remote Namangan build must still be dispatched!
        monkeypatch.setattr(ramguard, "can_start", lambda *a, **k: (False, "low Mac RAM"))
        monkeypatch.setattr(runner, "online", lambda timeout=3: True)

        card = Ticket(page_id="p1", ref="taxi-99", project="Taxi App", title="Build backend", status="In progress", jarvis="Queued", note="", sprint="", url="")
        monkeypatch.setattr(board, "queued", AsyncMock(return_value=[card]))
        monkeypatch.setattr(origin, "get", lambda ref: {"chat": ""})

        # Verify _tick launches remote ticket despite Mac RAM guard rejecting local tickets
        r = runner.Runner(AsyncMock())
        launched = []
        monkeypatch.setattr(r, "_launch", lambda t: launched.append(t.ref))
        await r._tick()
        assert launched == ["taxi-99"]

        # Verify full remote _work stream -> shot download -> sync back -> Done notification
        r._launch = runner.Runner._launch.__get__(r, runner.Runner)
        monkeypatch.setattr(r, "_write", AsyncMock(return_value=True))
        monkeypatch.setattr(board, "update", AsyncMock())           # the live steps
        monkeypatch.setattr(board, "append_log", AsyncMock())
        monkeypatch.setattr(remote, "sync_to_remote", AsyncMock(return_value=({"side_project/taxi_app": "https://github.com/Sanjarbek17/taxi-dispatch.git"}, [])))
        monkeypatch.setattr(remote, "prepare_remote_work", AsyncMock(return_value={"ok": True, "dirs": ["/home/namangan/dev/side_project/taxi_app"], "worktrees": []}))
        monkeypatch.setattr(remote, "start_remote_worker", AsyncMock(return_value={"ok": True, "pid": 888, "offset": 0}))

        polls = iter([
            {"ok": True, "known": True, "alive": True, "chunk": json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-n1", "step_type": "tool", "name": "Bash", "input": {"command": "pytest"}, "state": "ACTIVE"}}) + "\n", "next_offset": 100, "shots": []},
            {"ok": True, "known": True, "alive": False, "chunk": json.dumps({"event": "result", "result": {"status": "SUCCESS", "conversation_id": "conv-n1", "response": "Built on Namangan. Live at https://taxi-api.sanjarbek17.uz"}}) + "\n", "next_offset": 200, "shots": ["preview.png"]},
            {"ok": True, "known": True, "alive": False, "chunk": "", "next_offset": 200, "shots": ["preview.png"]},
        ])
        monkeypatch.setattr(remote, "poll_remote_worker", AsyncMock(side_effect=lambda *a, **k: next(polls)))
        monkeypatch.setattr(remote, "cleanup_remote_worker", AsyncMock(return_value={"ok": True, "kept": []}))
        shot_dl = AsyncMock(side_effect=lambda h, ref, names, d: [(d / "preview.png").write_bytes(b"PNG")])
        monkeypatch.setattr(remote, "download_remote_shots", shot_dl)
        sync_back = AsyncMock()
        monkeypatch.setattr(remote, "sync_from_remote", sync_back)
        monkeypatch.setattr(remote, "sync_hosted_dns", AsyncMock())
        monkeypatch.setattr(runner, "_save_session", lambda k, v: None)

        await r._work(card)
        r.notify.assert_awaited_once()
        notify_args = r.notify.call_args.args
        assert notify_args[1] == "done"
        assert "Built on Namangan" in notify_args[2]
        assert len(notify_args[3]) == 1 and notify_args[3][0].name == "preview.png"
        sync_back.assert_awaited_once()

    asyncio.run(_run())


def test_hosted_services_mcp_tool(monkeypatch):
    async def _run():
        monkeypatch.setattr(remote, "manage_hosted_services", AsyncMock(return_value="- namangan `taxi-api` (continuous): https://taxi-api.sanjarbek17.uz -> :8901 [🟢 active, healthy]"))
        srv = tools.make_server("Telegram")
        fn = srv._tool_manager._tools["hosted_services"].fn
        out = await fn(server="namangan", action="list")
        assert "https://taxi-api.sanjarbek17.uz" in out

    asyncio.run(_run())
