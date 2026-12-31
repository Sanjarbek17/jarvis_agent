"""Ticket e4846aa6: actively track running workers across all projects and automatically
detect, stop, and recover stalled or orphaned workers."""
import asyncio
import json
import sys
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from core import board, mac, runner, selfcheck
from core.board import Ticket
from scripts import node_agent


def _card(ref="f8a397c3", project="Theater", jarvis="Working", title="Screenshot portal"):
    return Ticket(page_id=f"p-{ref}", ref=ref, project=project, title=title, status="In progress",
                  jarvis=jarvis, note="", sprint="", url=f"https://notion.so/{ref}")


STALL_LOCAL_WORKER = """
import json, signal, sys, time
ignore_term = sys.argv[1] == "ignore_term"
if ignore_term:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
def out(e):
    sys.stdout.write(json.dumps(e) + "\\n"); sys.stdout.flush()
out({"event": "init", "conversation_id": "conv-stalled-1"})
out({"event": "step_update", "step_update": {
    "conversation_id": "conv-stalled-1", "step_index": 1, "state": "ACTIVE",
    "step_type": "tool", "tool_name": "run_command",
    "tool_info": {"name": "run_command", "parameters": {"CommandLine": "chromium --headless"}}}})
time.sleep(60)
"""


def _setup_local(monkeypatch, tmp_path, mode="normal"):
    script = tmp_path / "fake_agy.py"
    script.write_text(STALL_LOCAL_WORKER)
    real_exec = asyncio.create_subprocess_exec
    writes, logs, told, prompts, pids = [], [], [], [], []

    async def exec_(*cmd, **kw):
        prompts.append(cmd[cmd.index("-p") + 1])
        p = await real_exec(sys.executable, str(script), mode, **{k: v for k, v in kw.items() if k != "env"})
        pids.append(p.pid)
        return p

    async def update(t, **kw):
        writes.append((t.ref, kw))

    async def append_log(pid, lines):
        logs.extend(lines)

    async def notify(c, kind, text, photos):
        told.append((kind, text))

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", exec_)
    monkeypatch.setattr(runner.board, "update", update)
    monkeypatch.setattr(runner.board, "append_log", append_log)
    monkeypatch.setattr(runner, "project_dirs", lambda p: [tmp_path])
    monkeypatch.setattr(runner, "SHOTS", tmp_path)
    monkeypatch.setattr(runner, "LOGS", tmp_path)
    monkeypatch.setattr(runner, "SESSIONS", tmp_path / "sessions.json")
    monkeypatch.setattr(runner, "WORKER_STALL_SECONDS", 0.8)
    monkeypatch.setattr(runner, "STALL_KILL_GRACE", 0.3)
    monkeypatch.setattr(runner, "STALL_RETRY_GAP", 0.0)
    return writes, logs, told, prompts, pids, notify


def test_stalled_local_worker_is_killed_requeued_and_prompted(monkeypatch, tmp_path):
    writes, logs, told, prompts, pids, notify = _setup_local(monkeypatch, tmp_path, mode="ignore_term")
    r = runner.Runner(notify)

    # Stall #1 -> auto-requeued (1/2), process killed even though it ignored SIGTERM
    asyncio.run(asyncio.wait_for(r._work(_card("t-1", "Theater")), 15))
    assert len(pids) == 1 and not runner._pid_alive(pids[0], check_cmd=False)
    assert writes[-1][1]["jarvis"] == "Queued"
    assert "stalled" in writes[-1][1]["note"] and "(1/2)" in writes[-1][1]["note"]
    assert told == []
    assert any("Stalled: no worker activity" in line for line in logs)

    # Next attempt gets stall recovery context in its prompt
    # Stall #2 -> auto-requeued (2/2)
    asyncio.run(asyncio.wait_for(r._work(_card("t-1", "Theater")), 15))
    assert "stalled" in prompts[1] and "chromium" in prompts[1]
    assert writes[-1][1]["jarvis"] == "Queued" and "(2/2)" in writes[-1][1]["note"]
    assert told == []

    # Stall #3 -> exceeds MAX_STALL_RECOVERIES -> Failed + notified
    asyncio.run(asyncio.wait_for(r._work(_card("t-1", "Theater")), 15))
    assert writes[-1][1]["jarvis"] == "Failed"
    assert told and told[0][0] == "failed" and "stalled 3 times" in told[0][1]


def test_stalled_remote_worker_stops_and_recovers(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(runner, "SHOTS", tmp_path / "shots")
    monkeypatch.setattr(runner, "SESSIONS", tmp_path / "sessions.json")
    (tmp_path / "logs").mkdir()
    (tmp_path / "shots").mkdir()
    monkeypatch.setattr(runner, "NODE_NAME", "mac")
    monkeypatch.setattr(runner, "IS_MAC", True)
    monkeypatch.setattr(runner, "project_host", lambda p: "namangan")
    monkeypatch.setattr(board, "project_host", lambda p: "namangan")
    monkeypatch.setattr(runner, "PROJECTS", {"School": {"folders": ["backend/school_backend"], "host": "namangan"}})
    monkeypatch.setattr(runner, "WORKER_STALL_SECONDS", 0.5)
    monkeypatch.setattr(runner, "STALL_KILL_GRACE", 0.2)
    monkeypatch.setattr(runner, "STALL_RETRY_GAP", 0.0)

    writes, told, stop_calls = [], [], []

    async def fake_notify(c, kind, text, photos):
        told.append((kind, text))

    r = runner.Runner(fake_notify)

    async def fake_write(card, **kw):
        writes.append(kw)
        return True

    r._write = fake_write
    monkeypatch.setattr(board, "update", AsyncMock())               # the live steps
    monkeypatch.setattr(board, "append_log", AsyncMock())
    monkeypatch.setattr(runner.remote, "sync_to_remote", AsyncMock(return_value=({}, [])))
    monkeypatch.setattr(runner.remote, "prepare_remote_work", AsyncMock(return_value={"ok": True, "dirs": ["/srv/school"], "worktrees": []}))
    monkeypatch.setattr(runner.remote, "start_remote_worker", AsyncMock(return_value={"ok": True, "pid": 777, "offset": 0}))

    stopped_flag = {"stopped": False}

    async def fake_stop(host, ref, remove_worktrees=True):
        stop_calls.append((host, ref, remove_worktrees))
        stopped_flag["stopped"] = True
        return {"ok": True, "kept": []}

    monkeypatch.setattr(runner.remote, "stop_remote_worker", fake_stop)
    monkeypatch.setattr(runner.remote, "cleanup_remote_worker", AsyncMock(return_value={"ok": True, "kept": []}))
    monkeypatch.setattr(runner.remote, "sync_from_remote", AsyncMock())
    monkeypatch.setattr(runner.remote, "sync_hosted_dns", AsyncMock())

    step_chunk = json.dumps({
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "id": "1", "name": "Bash",
                                 "input": {"command": "pytest --headed"}}]},
    }) + "\n"
    first_poll = {"done": False}

    async def fake_poll(host, ref, offset):
        if not first_poll["done"]:
            first_poll["done"] = True
            return {"ok": True, "known": True, "alive": True, "chunk": step_chunk, "next_offset": len(step_chunk), "shots": []}
        if stopped_flag["stopped"]:
            return {"ok": True, "known": True, "alive": False, "chunk": "", "next_offset": len(step_chunk), "shots": []}
        return {"ok": True, "known": True, "alive": True, "chunk": "", "next_offset": len(step_chunk), "shots": []}

    monkeypatch.setattr(runner.remote, "poll_remote_worker", fake_poll)
    asyncio.run(asyncio.wait_for(r._work(_card("sch-1", "School")), 15))

    assert any(rm is False for _, _, rm in stop_calls)
    assert writes[-1]["jarvis"] == "Queued"
    assert "stalled" in writes[-1]["note"] and "pytest --headed" in writes[-1]["note"]
    assert told == []


def test_track_workers_updates_runner_status_and_triggers_watchdog(monkeypatch):
    r = runner.Runner(lambda *a: None)
    card = _card("j-1", "Jarvis")
    proc = runner.WorkerProc(pid=999999, initial_idle=2000.0)
    proc.current_step = "running: chromium"
    terminated = []
    proc.terminate = lambda: (setattr(proc, "terminate_at", time.monotonic()), terminated.append(1))
    r.current["j-1"] = card
    r.procs["j-1"] = proc
    r.running["j-1"] = object()
    r.project_of["j-1"] = "Jarvis"
    monkeypatch.setattr(runner, "WORKER_STALL_SECONDS", 100.0)

    r._track_workers()
    assert proc.stalled is True and terminated == [1]
    status = json.loads(runner.RUNNER_STATUS.read_text())
    assert status["running"] == ["j-1"]
    assert status["workers"][0]["ref"] == "j-1"
    assert status["workers"][0]["stalled"] is True


def test_recover_orphans_requeues_vanished_working_ticket(monkeypatch):
    orphan = _card("orp-1", "Yugur", jarvis="Working")
    writes = []

    async def with_jarvis(state):
        return [orphan] if state == "Working" else []

    async def fake_write(card, **kw):
        writes.append((card.ref, kw))
        return True

    monkeypatch.setattr(runner.board, "with_jarvis", with_jarvis)
    monkeypatch.setattr(runner, "ORPHAN_WORKING_AFTER", 1.0)
    r = runner.Runner(lambda *a: None)
    r._write = fake_write

    # First sight within grace window: not recovered yet
    asyncio.run(r._recover_orphans())
    assert writes == [] and "orp-1" in r._orphan_seen

    # Past grace window with still no live worker: automatically re-queued
    r._orphan_seen["orp-1"] = time.monotonic() - 10.0
    asyncio.run(r._recover_orphans())
    assert writes and writes[0][0] == "orp-1" and writes[0][1]["jarvis"] == "Queued"
    assert "disappeared" in writes[0][1]["note"]


def test_node_agent_cleanup_keeps_entry_until_worktrees_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(node_agent, "REMOTE_WORKERS", tmp_path / "rw.json")
    monkeypatch.setattr(node_agent, "_remote_pid_alive", lambda pid: False)
    node_agent._save_json_dict(tmp_path / "rw.json", {
        "abc": {"pid": 123, "project": "Theater", "worktrees": [["/repo", "/repo-wt-abc"]]},
    })

    # Stopping mid-run (remove_worktrees=False) keeps the record so status/cleanup still know worktrees
    res1 = node_agent.worker_cleanup("abc", remove_worktrees=False, stop_proc=True)
    assert res1["ok"] is True
    assert "abc" in node_agent._load_json_dict(tmp_path / "rw.json")

    # Final cleanup removes the record
    res2 = node_agent.worker_cleanup("abc", remove_worktrees=True, stop_proc=False)
    assert res2["ok"] is True
    assert "abc" not in node_agent._load_json_dict(tmp_path / "rw.json")


def test_mac_worker_stall_timeout_returns_error(monkeypatch, tmp_path):
    for name in ("LOGS", "SHOTS", "WORKDIR"):
        monkeypatch.setattr(mac, name, tmp_path)
    monkeypatch.setattr(mac, "SESSION", tmp_path / "session.json")
    monkeypatch.setattr(mac, "MAC_STALL_SECONDS", 0.2)

    class HungProc:
        def __init__(self):
            self.returncode = None
            self.stdout = self
            self.terminated = False

        async def readline(self):
            await asyncio.sleep(5)
            return b""

        def terminate(self):
            self.terminated = True

        async def wait(self):
            return -15

    hung = HungProc()

    async def exec_(*cmd, **kw):
        return hung

    monkeypatch.setattr(mac.asyncio, "create_subprocess_exec", exec_)
    text, _, _ = asyncio.run(mac.MacWorker().run("open app", "open it"))
    assert hung.terminated is True
    assert "stalled" in text.lower()


def test_selfcheck_flags_stalled_live_worker_and_snapshot_reports_idle(monkeypatch, tmp_path):
    monkeypatch.setattr(selfcheck, "SEEN", tmp_path / "seen.json")
    monkeypatch.setattr(selfcheck.ramguard, "describe", lambda s=None: "pressure normal")
    monkeypatch.setattr(runner, "LOGS", tmp_path)
    monkeypatch.setattr(runner, "WORKER_STALL_SECONDS", 60.0)
    runner.HEARTBEAT.touch()

    async def q():
        return []

    async def wj(state):
        return []

    monkeypatch.setattr(selfcheck.board, "queued", q)
    monkeypatch.setattr(selfcheck.board, "with_jarvis", wj)

    r = runner.Runner(lambda *a: None)
    card = _card("t-9", "Theater")
    proc = runner.WorkerProc(pid=1234, initial_idle=180.0)
    proc.current_step = "running: chromium"
    r.current["t-9"] = card
    r.procs["t-9"] = proc
    r.running["t-9"] = object()

    snap = r.snapshot()
    assert snap["workers"][0]["idle_seconds"] >= 180.0
    assert snap["workers"][0]["stalled"] is False

    facts, items = asyncio.run(selfcheck.gather(r, lambda: True))
    assert any("idle 3m" in f for f in facts)
    assert any(k == "stalled:t-9" for k, _ in items)


def test_adopted_stalled_worker_keeps_true_idle_across_replay_and_clears_on_done(monkeypatch, tmp_path):
    import os
    writes, logs, told, _, pids, notify = _setup_local(monkeypatch, tmp_path, mode="normal")
    monkeypatch.setattr(runner, "WORKER_STALL_SECONDS", 2.0)

    # Pre-create a worker log that was already quiet for 5 seconds before Jarvis restarted
    log_file = tmp_path / "Theater-adp1.jsonl"
    log_file.write_text(json.dumps({"event": "init", "conversation_id": "c-adp"}) + "\n")
    old = time.time() - 5.0
    os.utime(log_file, (old, old))

    # Spawn a sleeping process pretending to be the adopted worker
    import subprocess
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "claude"], start_new_session=True)
    try:
        adopt = {"pid": p.pid, "project": "Theater", "log": str(log_file), "offset": 0, "started": old, "host": runner.NODE_NAME}
        r = runner.Runner(notify)
        started = time.monotonic()
        asyncio.run(asyncio.wait_for(r._work(_card("adp1", "Theater"), adopt=adopt), 10))
        elapsed = time.monotonic() - started
        assert elapsed < 3.0                               # caught immediately using true pre-restart idle time
        assert writes[-1][1]["jarvis"] == "Queued" and "(1/2)" in writes[-1][1]["note"]
        assert "adp1" in json.loads(runner.STALL_RECOVERIES.read_text())
    finally:
        with __import__("contextlib").suppress(Exception):
            p.kill()
            p.wait()

    # Now simulate the next run succeeding -> STALL_RECOVERIES entry is cleared
    class DoneProc:
        def __init__(self, out):
            out.write(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Fixed."}}).encode() + b"\n")
            self.returncode, self.pid = 0, 1

        async def wait(self):
            return 0

    async def done_exec(*cmd, **kw):
        return DoneProc(kw["stdout"])

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", done_exec)
    asyncio.run(runner.Runner(notify)._work(_card("adp1", "Theater", jarvis="Queued")))
    assert "adp1" not in json.loads(runner.STALL_RECOVERIES.read_text())

