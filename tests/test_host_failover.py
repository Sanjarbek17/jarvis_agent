"""Namangan-hosted project workers fall back to Andijon when Namangan is offline (ticket 7434418b)."""
import asyncio
import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import httpx

from core import board, cluster, config, localboard, logmask, macjobs, maclink, origin, ramguard, remote, runner, tools


def _setup_andijon_runner(monkeypatch, tmp_path, *, namangan_online: bool):
    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    monkeypatch.setattr(localboard, "_ready", set())
    monkeypatch.setattr(runner, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(runner, "SHOTS", tmp_path / "shots")
    monkeypatch.setattr(runner, "SESSIONS", tmp_path / "sessions.json")
    (tmp_path / "logs").mkdir(exist_ok=True)
    (tmp_path / "shots").mkdir(exist_ok=True)
    monkeypatch.setattr(runner, "IS_MAC", False)
    monkeypatch.setattr(runner, "NODE_NAME", "andijon")
    monkeypatch.setitem(config.PROJECTS, "Theater", {"folders": ["backend/madaniyat_backend"], "local": True, "host": "namangan"})
    monkeypatch.setattr(config, "reload_projects", lambda: None)
    monkeypatch.setattr(runner, "PROJECTS", config.PROJECTS)
    monkeypatch.setattr(runner, "project_host", config.project_host)
    monkeypatch.setattr(board, "project_host", config.project_host)
    monkeypatch.setattr(runner, "project_stopped", lambda p: "")
    monkeypatch.setattr(runner, "limited_until", lambda: 0.0)
    monkeypatch.setattr(runner.usagewatch, "report_reset", lambda: asyncio.sleep(0))
    monkeypatch.setattr(runner, "online", lambda timeout=3: True)
    monkeypatch.setattr(runner.accounts, "configured_engine", lambda e: "claude")
    monkeypatch.setattr(runner.accounts, "active_engine", lambda e: "claude")
    monkeypatch.setattr(runner, "projects_version", lambda: 0)
    monkeypatch.setattr(origin, "get", lambda ref: {"chat": ""})
    monkeypatch.setattr(runner, "_save_session", lambda k, v: None)
    monkeypatch.setattr(runner.gitsync, "auto_ensure_project", AsyncMock())
    monkeypatch.setattr(runner.gitsync, "auto_sync_project", AsyncMock())
    monkeypatch.setattr(remote, "node_available", AsyncMock(side_effect=lambda h, fresh=False: h == "andijon" or (h == "namangan" and namangan_online)))

    r = runner.Runner(AsyncMock())
    r._projects_ver = 0
    return r


def test_node_available_checks_https_then_ssh_and_caches(monkeypatch):
    async def _run():
        monkeypatch.setattr(remote, "under_tests", lambda: False)
        monkeypatch.setattr(remote.config, "NODE_NAME", "andijon")
        monkeypatch.setattr(remote.config, "IS_MAC", False)
        monkeypatch.setattr(cluster, "node_urls", lambda: {"namangan": "https://node-namangan.sanjarbek17.uz"})

        # Current host is always online without probing
        assert await remote.node_available("andijon") is True

        # HTTPS /health 200 -> True and cached
        calls = {"https": 0}
        real_client = httpx.AsyncClient

        def ok_handler(request: httpx.Request) -> httpx.Response:
            calls["https"] += 1
            return httpx.Response(200, json={"ok": True, "node": "namangan"})

        monkeypatch.setattr(remote.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(ok_handler), **kw))
        assert await remote.node_available("namangan") is True
        assert await remote.node_available("namangan") is True
        assert calls["https"] == 1

        # mark_node_offline invalidates cache immediately
        remote.mark_node_offline("namangan")
        assert await remote.node_available("namangan") is False

        # HTTPS down, SSH RPC /health succeeds -> True
        def fail_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("down", request=request)

        monkeypatch.setattr(remote.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(fail_handler), **kw))
        monkeypatch.setattr(remote, "_ssh_rpc", AsyncMock(return_value={"ok": True, "node": "namangan"}))
        assert await remote.node_available("namangan", fresh=True) is True

        # Both HTTPS and SSH fail -> False
        monkeypatch.setattr(remote, "_ssh_rpc", AsyncMock(side_effect=TimeoutError("ssh timeout")))
        assert await remote.node_available("namangan", fresh=True) is False

    asyncio.run(_run())


def test_tick_and_work_run_namangan_project_on_andijon_when_namangan_offline(monkeypatch, tmp_path):
    async def _run():
        r = _setup_andijon_runner(monkeypatch, tmp_path, namangan_online=False)
        theater_dir = tmp_path / "dev" / "backend" / "madaniyat_backend"
        theater_dir.mkdir(parents=True)
        monkeypatch.setattr(runner, "DEV", tmp_path / "dev")
        monkeypatch.setattr(runner, "project_dirs", lambda p: [theater_dir])

        t = localboard.add_ticket("Theater", "Check Satira GPU", "fix gpu", queued=True)
        monkeypatch.setattr(board, "queued", AsyncMock(return_value=[localboard.get(t.ref)]))

        # _tick checks ramguard for the local fallback worker on Andijon
        monkeypatch.setattr(ramguard, "can_start", lambda *a, **k: (False, "low RAM on Andijon"))
        launched = []
        monkeypatch.setattr(r, "_launch", lambda card: launched.append(card.ref))
        await r._tick()
        assert launched == []
        assert "low RAM on Andijon" in r.wait_reason

        # When RAM is available, _tick launches it
        monkeypatch.setattr(ramguard, "can_start", lambda *a, **k: (True, ""))
        await r._tick()
        assert launched == [t.ref]

        # _work executes locally on Andijon with ANDIJON server prompt & note
        r._launch = runner.Runner._launch.__get__(r, runner.Runner)
        writes = []

        async def fake_write(card, **kw):
            writes.append(kw)
            return True

        monkeypatch.setattr(r, "_write", fake_write)
        seen_cmds = []

        class FakeProc:
            pid = 9191
            returncode = 0

            async def wait(self):
                return 0

        async def fake_exec(*cmd, cwd=None, env=None, stdout=None, **kw):
            seen_cmds.append((cmd, cwd, env))
            stdout.write((json.dumps({"type": "result", "result": "Fixed on Andijon", "is_error": False}) + "\n").encode())
            stdout.flush()
            return FakeProc()

        monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", fake_exec)
        await r._work(localboard.get(t.ref))

        assert seen_cmds, "local Andijon worker should have started"
        cmd, cwd, _ = seen_cmds[0]
        cmd = logmask.unwrap(cmd)       # the worker runs through the log-masking pipe
        assert Path(cwd) == theater_dir
        prompt = cmd[2]
        assert "REMOTE SERVER ENVIRONMENT (ANDIJON)" in prompt
        assert "starting on andijon (namangan offline)" in writes[0]["note"]
        r.notify.assert_awaited_once()
        assert r.notify.call_args.args[1] == "done"

    asyncio.run(_run())


def test_pinned_namangan_ticket_waits_when_namangan_offline(monkeypatch, tmp_path):
    async def _run():
        r = _setup_andijon_runner(monkeypatch, tmp_path, namangan_online=False)
        pinned = localboard.add_ticket("Theater", "Namangan-only task", "run on namangan", queued=True, host="namangan")
        monkeypatch.setattr(board, "queued", AsyncMock(return_value=[localboard.get(pinned.ref)]))

        launched = []
        monkeypatch.setattr(r, "_launch", lambda card: launched.append(card.ref))
        await r._tick()
        assert launched == []
        assert "namangan" in r.wait_reason

        writes = []
        monkeypatch.setattr(r, "_write", AsyncMock(side_effect=lambda c, **kw: writes.append(kw) or True))
        await r._work(localboard.get(pinned.ref))
        assert writes == []
        assert pinned.ref in r.finished and pinned.ref not in r.hosts

    asyncio.run(_run())


def test_mac_routes_namangan_project_to_andijon_when_namangan_offline(monkeypatch, tmp_path):
    async def _run():
        monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
        monkeypatch.setattr(localboard, "_ready", set())
        monkeypatch.setattr(runner, "LOGS", tmp_path / "logs")
        monkeypatch.setattr(runner, "SHOTS", tmp_path / "shots")
        (tmp_path / "logs").mkdir()
        (tmp_path / "shots").mkdir()
        monkeypatch.setattr(runner, "IS_MAC", True)
        monkeypatch.setattr(runner, "NODE_NAME", "mac")
        monkeypatch.setitem(config.PROJECTS, "Theater", {"folders": ["backend/madaniyat_backend"], "local": True, "host": "namangan"})
        monkeypatch.setattr(config, "reload_projects", lambda: None)
        monkeypatch.setattr(runner, "PROJECTS", config.PROJECTS)
        monkeypatch.setattr(runner, "project_host", config.project_host)
        monkeypatch.setattr(board, "project_host", config.project_host)
        monkeypatch.setattr(runner, "project_stopped", lambda p: "")
        monkeypatch.setattr(runner, "online", lambda timeout=3: True)
        monkeypatch.setattr(origin, "get", lambda ref: {"chat": ""})
        monkeypatch.setattr(runner, "_save_session", lambda k, v: None)
        monkeypatch.setattr(runner.gitsync, "auto_ensure_project", AsyncMock())
        monkeypatch.setattr(runner.gitsync, "auto_sync_project", AsyncMock())
        monkeypatch.setattr(remote, "node_available", AsyncMock(side_effect=lambda h, fresh=False: h == "andijon"))

        r = runner.Runner(AsyncMock())
        monkeypatch.setattr(r, "_write", AsyncMock(return_value=True))
        sync_to = AsyncMock(return_value=({}, []))
        prep = AsyncMock(return_value={"ok": True, "dirs": ["/home/andijon/dev/backend/madaniyat_backend"], "worktrees": []})
        start_w = AsyncMock(return_value={"ok": True, "pid": 555, "offset": 0})
        monkeypatch.setattr(remote, "sync_to_remote", sync_to)
        monkeypatch.setattr(remote, "prepare_remote_work", prep)
        monkeypatch.setattr(remote, "start_remote_worker", start_w)
        monkeypatch.setattr(remote, "cleanup_remote_worker", AsyncMock(return_value={"ok": True, "kept": []}))
        monkeypatch.setattr(remote, "sync_from_remote", AsyncMock())
        monkeypatch.setattr(remote, "sync_hosted_dns", AsyncMock())
        polls = iter([
            {"ok": True, "known": True, "alive": False, "chunk": json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Done on Andijon"}}) + "\n", "next_offset": 100, "shots": []},
            {"ok": True, "known": True, "alive": False, "chunk": "", "next_offset": 100, "shots": []},
        ])
        monkeypatch.setattr(remote, "poll_remote_worker", AsyncMock(side_effect=lambda *a, **k: next(polls)))

        t = localboard.add_ticket("Theater", "Check Satira GPU", "fix gpu", queued=True)
        await r._work(localboard.get(t.ref))
        assert sync_to.await_args.args[0] == "andijon"
        assert prep.await_args.args[0] == "andijon"
        assert start_w.await_args.args[0] == "andijon"

    asyncio.run(_run())


def test_runtime_remote_prepare_failure_falls_back_to_andijon(monkeypatch, tmp_path):
    async def _run():
        # Initially node_available says namangan is online, then prepare_remote_work fails -> immediate fallback to Andijon
        r = _setup_andijon_runner(monkeypatch, tmp_path, namangan_online=True)
        theater_dir = tmp_path / "dev" / "backend" / "madaniyat_backend"
        theater_dir.mkdir(parents=True)
        monkeypatch.setattr(runner, "DEV", tmp_path / "dev")
        monkeypatch.setattr(runner, "project_dirs", lambda p: [theater_dir])

        monkeypatch.setattr(remote, "sync_to_remote", AsyncMock(return_value=({}, [])))
        monkeypatch.setattr(remote, "prepare_remote_work", AsyncMock(side_effect=RuntimeError("SSH timed out")))
        writes = []
        monkeypatch.setattr(r, "_write", AsyncMock(side_effect=lambda c, **kw: writes.append(kw) or True))

        class FakeProc:
            pid = 8282
            returncode = 0

            async def wait(self):
                return 0

        async def fake_exec(*cmd, cwd=None, env=None, stdout=None, **kw):
            stdout.write((json.dumps({"type": "result", "result": "Recovered on Andijon", "is_error": False}) + "\n").encode())
            stdout.flush()
            return FakeProc()

        monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", fake_exec)
        t = localboard.add_ticket("Theater", "Check Satira GPU", "fix gpu", queued=True)
        await r._work(localboard.get(t.ref))

        assert any("starting on andijon (namangan offline)" in (w.get("note") or "") for w in writes)
        assert r.notify.call_args.args[1] == "done"

    asyncio.run(_run())


def test_tools_queue_ticket_and_add_task_support_explicit_host(monkeypatch, tmp_path):
    async def _run():
        monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
        monkeypatch.setattr(localboard, "_ready", set())
        monkeypatch.setitem(config.PROJECTS, "Theater", {"folders": [], "local": True, "host": "namangan"})
        monkeypatch.setattr(config, "reload_projects", lambda: None)
        monkeypatch.setattr(runner, "project_stopped", lambda p: "")
        monkeypatch.setattr(tools, "project_stopped", lambda p: "")
        monkeypatch.setattr(board, "boards", lambda: {"Theater": "local"})

        srv = tools.make_server("Telegram")
        add_fn = srv._tool_manager._tools["add_task"].fn
        queue_fn = srv._tool_manager._tools["queue_ticket"].fn

        # add_task with host="andijon"
        out = await add_fn(project="Theater", task="GPU check", request="Check the GPU works", done_when="its status is reported", host="andijon")
        assert "for andijon" in out
        ref = out.split("Added ticket ")[1].split(" ")[0]
        assert localboard.get(ref).host == "andijon"

        # queue_ticket updates a Queued ticket's host from mac back to project default or andijon
        t2 = localboard.add_ticket("Theater", "Satira GPU", "check", queued=True, host="mac")
        upd = await queue_fn(project="Theater", ticket=t2.ref, host="andijon")
        assert "Updated" in upd and "andijon" in upd
        assert localboard.get(t2.ref).host == "andijon"

        clr = await queue_fn(project="Theater", ticket=t2.ref, host="project")
        assert "Theater's default host" in clr
        assert localboard.get(t2.ref).host == ""

    asyncio.run(_run())


def test_ensure_local_repos_clones_missing_from_mac_and_follows_dev(monkeypatch, tmp_path):
    async def _run():
        r = _setup_andijon_runner(monkeypatch, tmp_path, namangan_online=False)
        monkeypatch.setattr(runner, "DEV", tmp_path / "dev")
        (tmp_path / "dev").mkdir(exist_ok=True)
        monkeypatch.setattr(runner.gitsync, "auto_enabled", lambda: True)
        monkeypatch.setattr(maclink, "available", AsyncMock(return_value=True))
        monkeypatch.setattr(maclink, "call", AsyncMock(return_value={
            "ok": True,
            "origins": {"backend/madaniyat_backend": "https://github.com/BHGroupAI/madaniyat_backend.git"},
            "non_git": [],
        }))

        cloned = []
        followed = []

        def fake_run(cmd, **kw):
            cloned.append(cmd)
            Path(cmd[-1]).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(runner.subprocess, "run", fake_run)
        monkeypatch.setattr(runner.gitsync, "follow_dev_folders", lambda folders: followed.append(list(folders)) or {})
        monkeypatch.setattr(runner, "project_dirs", lambda p: [tmp_path / "dev" / "backend" / "madaniyat_backend"])

        card = localboard.add_ticket("Theater", "GPU check", "check")
        dirs = await r._ensure_local_repos(card, need_parallel=False)
        assert cloned and cloned[0][:3] == ["git", "clone", "https://github.com/BHGroupAI/madaniyat_backend.git"]
        assert followed == [["backend/madaniyat_backend"]]
        assert dirs == [tmp_path / "dev" / "backend" / "madaniyat_backend"]

        # Verify macjobs.discover_repos handler directly too
        monkeypatch.setattr(remote, "discover_project_repos", lambda folders: ({"a": "https://example/a.git"}, []))
        h = macjobs.handlers(None, None)["discover_repos"]
        res = await h({"folders": ["a"]})
        assert res == {"origins": {"a": "https://example/a.git"}, "non_git": []}

    asyncio.run(_run())


def test_namangan_remains_primary_and_any_available_host_can_run_tickets(monkeypatch, tmp_path):
    async def _run():
        assert cluster.DEFAULT_ORDER == ("namangan", "andijon", "mac")
        assert config.DEFAULT_HOST == "namangan"

        monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
        monkeypatch.setattr(localboard, "_ready", set())
        monkeypatch.setitem(config.PROJECTS, "Theater", {"folders": [], "local": True, "host": "namangan"})
        monkeypatch.setattr(config, "reload_projects", lambda: None)
        monkeypatch.setattr(board, "project_host", config.project_host)

        t = localboard.add_ticket("Theater", "Task", "check")
        r = runner.Runner(AsyncMock())

        # On Mac with both Namangan and Andijon offline -> falls back to Mac (not stuck)
        monkeypatch.setattr(runner, "IS_MAC", True)
        monkeypatch.setattr(runner, "NODE_NAME", "mac")
        monkeypatch.setattr(remote, "node_available", AsyncMock(return_value=False))
        assert await r._resolve_host(localboard.get(t.ref)) == "mac"

        # If a third server exists and is online while Namangan is offline -> picks any online server before Mac
        monkeypatch.setattr(runner, "REMOTE_HOSTS", ("andijon", "namangan", "hetzner"))
        monkeypatch.setattr(remote, "node_available", AsyncMock(side_effect=lambda h, fresh=False: h == "hetzner"))
        assert await r._resolve_host(localboard.get(t.ref)) == "hetzner"

    asyncio.run(_run())


def _start_failure_setup(monkeypatch, tmp_path, pinned):
    r = _setup_andijon_runner(monkeypatch, tmp_path, namangan_online=True)
    theater_dir = tmp_path / "dev" / "backend" / "madaniyat_backend"
    theater_dir.mkdir(parents=True)
    monkeypatch.setattr(runner, "DEV", tmp_path / "dev")
    monkeypatch.setattr(runner, "project_dirs", lambda p: [theater_dir])
    monkeypatch.setattr(runner, "REQUEUED", tmp_path / "requeued.json")
    monkeypatch.setattr(runner, "FORGET", tmp_path / "forget.json")
    monkeypatch.setattr(runner, "WORKERS", tmp_path / "workers.json") if hasattr(runner, "WORKERS") else None
    monkeypatch.setattr(remote, "sync_to_remote", AsyncMock(return_value=({}, [])))
    monkeypatch.setattr(remote, "prepare_remote_work", AsyncMock(return_value={"ok": True, "dirs": ["/x"], "worktrees": []}))
    monkeypatch.setattr(remote, "start_remote_worker", AsyncMock(side_effect=RuntimeError(
        "SSH RPC POST /workers/start on namangan failed (255): Host key verification failed.")))
    monkeypatch.setattr(runner, "_release_remote", AsyncMock(return_value={}))
    monkeypatch.setattr(remote, "sync_from_remote", AsyncMock())
    monkeypatch.setattr(remote, "sync_hosted_dns", AsyncMock())
    marked = []
    monkeypatch.setattr(remote, "mark_node_offline", marked.append)
    writes = []
    monkeypatch.setattr(r, "_write", AsyncMock(side_effect=lambda c, **kw: writes.append(kw) or True))
    t = localboard.add_ticket("Theater", "Check GPU", "x", queued=True)
    if pinned:
        monkeypatch.setattr(board, "pinned_to", lambda c: "namangan")
    return r, t, writes, marked


def test_unpinned_ticket_whose_start_fails_on_host_key_error_is_queued_for_another_server(monkeypatch, tmp_path):
    async def _run():
        r, t, writes, marked = _start_failure_setup(monkeypatch, tmp_path, pinned=False)
        await r._work(localboard.get(t.ref))
        assert marked == ["namangan"]
        assert any(w.get("jarvis") == "Queued" and "couldn't start on namangan" in (w.get("note") or "") for w in writes)
        assert not r.notify.called or r.notify.call_args.args[1] != "failed"

    asyncio.run(_run())


def test_pinned_ticket_whose_start_fails_still_fails(monkeypatch, tmp_path):
    async def _run():
        r, t, writes, marked = _start_failure_setup(monkeypatch, tmp_path, pinned=True)
        await r._work(localboard.get(t.ref))
        assert r.notify.call_args.args[1] == "failed"

    asyncio.run(_run())
