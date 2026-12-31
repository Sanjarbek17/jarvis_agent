"""Ticket a038daae: runner log parsing handles NUL-padded / invalid bytes and prevents log-hole races on restart."""
import asyncio
import json
from unittest.mock import AsyncMock

from core import board, maclink, origin, remote, runner
from core.board import Ticket
from scripts import node_agent


def _card(ref="5bfad5db", project="Apartment Search", jarvis="Queued"):
    return Ticket(
        page_id="p-" + ref,
        ref=ref,
        project=project,
        title="Test worker log parsing",
        status="In progress",
        jarvis=jarvis,
        note="",
        sprint="",
        url="",
    )


def test_parse_log_line_handles_nul_padding_invalid_utf8_and_non_dict():
    result_line = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}).encode()

    # Exact utf-32-be trigger from ticket 5bfad5db (NUL sparse hole followed by JSON)
    assert runner.parse_log_line(b"\x00" * 4000 + result_line) == {
        "event": "result",
        "result": {"status": "SUCCESS", "response": "ok"},
    }
    # UTF-16-BE / UTF-32-LE / BOM patterns
    assert runner.parse_log_line(b"\x00\x00" + result_line) is not None
    assert runner.parse_log_line(b"\xef\xbb\xbf" + result_line) is not None
    # Pure NUL padding or whitespace -> skipped cleanly
    assert runner.parse_log_line(b"\x00" * 1024) is None
    assert runner.parse_log_line(b"   \n") is None
    # Invalid UTF-8 bytes (never raises UnicodeDecodeError)
    assert runner.parse_log_line(b"\xff\xfe\x80\x81") is None
    assert runner.parse_log_line(b"\xff" + result_line) is None
    # Valid JSON that isn't a dict -> ignored cleanly
    assert runner.parse_log_line(b"123") is None
    assert runner.parse_log_line(b"[]") is None
    assert runner.parse_log_line(b"null") is None


def test_last_step_and_progress_text_handle_nul_and_invalid_bytes(tmp_path):
    p = tmp_path / "Proj-t1.jsonl"
    p.write_bytes(
        b"\x00" * 5000
        + json.dumps({
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "ACTIVE",
                "step_type": "tool",
                "tool_name": "edit_file",
                "tool_info": {"name": "edit_file", "parameters": {"Path": "/core/runner.py"}},
            },
        }).encode()
        + b"\n\xff\xfe\x80\n123\n"
        + b"\x00" * 16
        + json.dumps({
            "event": "result",
            "result": {"status": "SUCCESS", "response": "Fixed.", "duration_seconds": 60.0},
        }).encode()
        + b"\n"
    )
    assert runner.last_step(p)[0] == "finishing up"
    txt = runner.progress_text(p, running=False)
    assert "Editing runner.py" in txt
    assert "Fixed." in txt


def test_remote_worker_does_not_crash_on_nul_padded_or_invalid_log_chunks(tmp_path, monkeypatch):
    async def _run():
        monkeypatch.setattr(runner, "LOGS", tmp_path / "logs")
        monkeypatch.setattr(runner, "SHOTS", tmp_path / "shots")
        monkeypatch.setattr(runner, "SESSIONS", tmp_path / "sessions.json")
        (tmp_path / "logs").mkdir()
        (tmp_path / "shots").mkdir()

        monkeypatch.setattr(runner, "NODE_NAME", "namangan")
        monkeypatch.setattr(runner, "IS_MAC", False)
        monkeypatch.setattr(runner, "project_host", lambda p: "mac")
        monkeypatch.setattr(board, "project_host", lambda p: "mac")
        monkeypatch.setattr(runner, "PROJECTS", {"Apartment Search": {"folders": ["side_project/apt"], "host": "mac"}})
        monkeypatch.setattr(origin, "get", lambda ref: {"chat": ""})
        monkeypatch.setattr(runner, "_save_session", lambda k, v: None)
        monkeypatch.setattr(maclink, "available", AsyncMock(return_value=True))
        monkeypatch.setattr(board, "update", AsyncMock())
        monkeypatch.setattr(board, "append_log", AsyncMock())
        monkeypatch.setattr(board, "body_lines", AsyncMock(return_value=[]))   # never the real Notion
        monkeypatch.setattr(runner.gitsync, "auto_ensure_project", AsyncMock())
        monkeypatch.setattr(runner.gitsync, "auto_sync_project", AsyncMock())

        r = runner.Runner(AsyncMock())
        monkeypatch.setattr(r, "_write", AsyncMock(return_value=True))
        monkeypatch.setattr(remote, "sync_to_remote", AsyncMock(return_value=({}, [])))
        monkeypatch.setattr(remote, "prepare_remote_work", AsyncMock(return_value={"ok": True, "dirs": ["/tmp/apt"], "worktrees": []}))
        monkeypatch.setattr(remote, "start_remote_worker", AsyncMock(return_value={"ok": True, "pid": 999, "offset": 0}))
        monkeypatch.setattr(remote, "cleanup_remote_worker", AsyncMock(return_value={"ok": True, "kept": []}))
        monkeypatch.setattr(remote, "sync_from_remote", AsyncMock())
        monkeypatch.setattr(remote, "sync_hosted_dns", AsyncMock())

        nul_chunk = ("\x00" * 5000) + json.dumps({
            "event": "step_update",
            "step_update": {"conversation_id": "conv-1", "step_type": "tool", "tool_name": "read_file",
                            "tool_info": {"name": "read_file", "parameters": {"Path": "/x/a.py"}}, "state": "ACTIVE"},
        }) + "\n"
        bad_and_result = "\x00\x00\x00\n\ufffd\ufffd\n123\n" + ("\x00" * 32) + json.dumps({
            "event": "result",
            "result": {"status": "SUCCESS", "conversation_id": "conv-1", "response": "Completed cleanly."},
        }) + "\n"

        polls = iter([
            {"ok": True, "known": True, "alive": True, "chunk": nul_chunk, "next_offset": len(nul_chunk), "shots": []},
            {"ok": True, "known": True, "alive": False, "chunk": bad_and_result, "next_offset": len(nul_chunk) + len(bad_and_result), "shots": []},
            {"ok": True, "known": True, "alive": False, "chunk": "", "next_offset": len(nul_chunk) + len(bad_and_result), "shots": []},
        ])
        monkeypatch.setattr(remote, "poll_remote_worker", AsyncMock(side_effect=lambda *a, **k: next(polls)))

        await r._work(_card())
        r.notify.assert_awaited_once()
        assert r.notify.call_args.args[1] == "done"
        assert "Completed cleanly." in r.notify.call_args.args[2]

    asyncio.run(_run())


def test_local_worker_does_not_crash_on_nul_padded_and_invalid_bytes(tmp_path, monkeypatch):
    async def _run():
        monkeypatch.setattr(runner, "LOGS", tmp_path / "logs")
        monkeypatch.setattr(runner, "SHOTS", tmp_path / "shots")
        monkeypatch.setattr(runner, "SESSIONS", tmp_path / "sessions.json")
        monkeypatch.setattr(runner, "project_dirs", lambda p: [tmp_path])
        monkeypatch.setattr(board, "update", AsyncMock())
        monkeypatch.setattr(board, "append_log", AsyncMock())
        monkeypatch.setattr(board, "body_lines", AsyncMock(return_value=[]))   # never the real Notion
        monkeypatch.setattr(runner.gitsync, "auto_ensure_project", AsyncMock())
        monkeypatch.setattr(runner.gitsync, "auto_sync_project", AsyncMock())
        (tmp_path / "logs").mkdir()
        (tmp_path / "shots").mkdir()

        class FakeProc:
            def __init__(self, out):
                out.write(
                    b"\x00" * 4096
                    + json.dumps({"event": "init", "conversation_id": "c-1"}).encode()
                    + b"\n\xff\xfe\x80\n"
                    + b"\x00" * 200
                    + json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Local ok."}}).encode()
                    + b"\n"
                )
                out.flush()
                self.returncode, self.pid = 0, 123

            async def wait(self):
                return self.returncode

        monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", AsyncMock(side_effect=lambda *c, **kw: FakeProc(kw["stdout"])))
        r = runner.Runner(AsyncMock())
        monkeypatch.setattr(r, "_write", AsyncMock(return_value=True))
        await r._work(_card(ref="loc-1", project="Jarvis"))
        r.notify.assert_awaited_once()
        assert r.notify.call_args.args[1] == "done"
        assert "Local ok." in r.notify.call_args.args[2]

    asyncio.run(_run())


def test_node_agent_worker_start_unlinks_old_log_and_stops_stale_worker(tmp_path, monkeypatch):
    monkeypatch.setattr(node_agent, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(node_agent, "SHOTS", tmp_path / "shots")
    monkeypatch.setattr(node_agent, "REMOTE_WORKERS", tmp_path / "remote_workers.json")
    monkeypatch.setattr(node_agent.accounts, "claude_cli", lambda: "/bin/claude")

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    log_path = logs_dir / "P-r1.jsonl"
    log_path.write_bytes(b"old line\n")
    stale_fd = log_path.open("rb+")
    stale_fd.seek(50_000)

    stopped = []
    monkeypatch.setattr(node_agent, "_stop_pid_group", lambda pid: stopped.append(pid) or True)

    class FakePopen:
        def __init__(self, cmd, stdout=None, **kw):
            self.pid = 222
            stdout.write(b'{"event":"init"}\n')
            stdout.flush()

    monkeypatch.setattr(node_agent.subprocess, "Popen", FakePopen)
    (tmp_path / "remote_workers.json").write_text(json.dumps({"r1": {"pid": 111, "log": str(log_path)}}))

    res = node_agent.worker_start({"project": "P", "ref": "r1", "cwd": str(tmp_path), "engine": "claude", "prompt": "hi"})
    assert res["ok"] is True
    assert stopped == [111]

    # Even if a stale fd writes at its old high offset, it writes to the unlinked old inode,
    # never creating a NUL hole in the new log file.
    stale_fd.write(b'{"event":"stale"}\n')
    stale_fd.flush()
    stale_fd.close()

    data = log_path.read_bytes()
    assert b"\x00" not in data
    assert data == b'{"event":"init"}\n'


def test_recover_waits_briefly_for_maclink_and_adopts_from_saved_remote_offset(tmp_path, monkeypatch):
    async def _run():
        monkeypatch.setattr(runner, "LOGS", tmp_path / "logs")
        monkeypatch.setattr(runner, "SHOTS", tmp_path / "shots")
        (tmp_path / "logs").mkdir()
        (tmp_path / "shots").mkdir()

        monkeypatch.setattr(runner, "NODE_NAME", "namangan")
        monkeypatch.setattr(runner, "IS_MAC", False)
        monkeypatch.setattr(runner, "project_host", lambda p: "mac")
        monkeypatch.setattr(board, "project_host", lambda p: "mac")
        monkeypatch.setattr(maclink, "LOCAL_AGENT", "http://127.0.0.1:8780")

        card = _card(ref="mac-adopt", jarvis="Working")
        log_path = tmp_path / "logs" / "Apartment Search-mac-adopt.jsonl"
        first_line = json.dumps({"event": "init", "conversation_id": "c-1"}).encode() + b"\n"
        log_path.write_bytes(first_line)
        runner._set_worker("mac-adopt", {
            "pid": 555,
            "project": "Apartment Search",
            "log": str(log_path),
            "offset": 0,
            "remote_offset": len(first_line),
            "host": "mac",
            "engine": "antigravity",
        })

        monkeypatch.setattr(board, "with_jarvis", AsyncMock(return_value=[card]))
        poll_offsets = []

        async def fake_poll(host, ref, off):
            poll_offsets.append(off)
            if len(poll_offsets) == 1:
                raise RuntimeError("The Mac isn't connected")
            if off == 0:
                return {"ok": True, "known": True, "alive": True, "file_size": len(first_line), "chunk": "", "next_offset": 0}
            return {
                "ok": True,
                "known": True,
                "alive": False,
                "chunk": json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Adopted ok."}}) + "\n"
                if off == len(first_line)
                else "",
                "next_offset": len(first_line) + 80,
                "shots": [],
            }

        real_sleep = asyncio.sleep
        monkeypatch.setattr(runner.asyncio, "sleep", lambda s: real_sleep(0))
        monkeypatch.setattr(remote, "poll_remote_worker", fake_poll)
        monkeypatch.setattr(remote, "cleanup_remote_worker", AsyncMock(return_value={"ok": True, "kept": []}))
        monkeypatch.setattr(remote, "sync_from_remote", AsyncMock())
        monkeypatch.setattr(remote, "sync_hosted_dns", AsyncMock())
        monkeypatch.setattr(runner, "_save_session", lambda k, v: None)
        monkeypatch.setattr(board, "update", AsyncMock())
        monkeypatch.setattr(board, "append_log", AsyncMock())
        monkeypatch.setattr(board, "body_lines", AsyncMock(return_value=[]))   # never the real Notion
        monkeypatch.setattr(runner.gitsync, "auto_sync_project", AsyncMock())

        r = runner.Runner(AsyncMock())
        monkeypatch.setattr(r, "_write", AsyncMock(return_value=True))
        await r._recover()
        assert "mac-adopt" in r.running
        await r.running["mac-adopt"]

        # Adoption poll resumed from saved remote_offset (not 0!)
        assert len(first_line) in poll_offsets
        assert r.notify.call_args.args[1] == "done"
        assert "Adopted ok." in r.notify.call_args.args[2]

    asyncio.run(_run())
