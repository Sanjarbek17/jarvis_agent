"""The Mac link and the relay to the active node (ticket 757ea014): while a server runs Jarvis, Mac-only jobs are
still done on the Mac (it polls the servers' node agents), and scripts on a standby node reach the running Jarvis."""
import asyncio
import base64
import json
import socket

import pytest
import uvicorn
from starlette.testclient import TestClient

from core import cluster, maclink, outbox, relay, remote, state_sync, tools
from scripts import node_agent


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --- the queue in the node agent ---------------------------------------------------------------

def test_queue_hands_a_job_to_the_mac_and_its_answer_back():
    async def go():
        clock = {"t": 100.0}
        q = maclink.MacQueue(clock=lambda: clock["t"])
        assert not q.online()
        assert "isn't connected" in (await q.call("run", {}, timeout=1))["error"]   # the Mac never polled

        poll = asyncio.create_task(q.poll(set(), wait=5))
        await asyncio.sleep(0)
        assert q.online()                                     # a poll is waiting: linked
        call = asyncio.create_task(q.call("run", {"script": "ls"}, timeout=5))
        jobs = await poll
        assert [(j["op"], j["args"]) for j in jobs] == [("run", {"script": "ls"})]
        assert q.result(jobs[0]["id"], {"ok": True, "text": "exit 0"})
        assert await call == {"ok": True, "text": "exit 0"}
        assert not q.waiting and not q.taken

        clock["t"] += maclink.ONLINE_FOR + 1                  # nothing heard from the Mac for a while
        assert not q.online()
    asyncio.run(go())


def test_a_job_the_mac_lost_fails_at_once_instead_of_waiting_hours():
    async def go():
        clock = {"t": 0.0}
        q = maclink.MacQueue(clock=lambda: clock["t"])
        q.last_poll = 0.0
        q.polling = 1                                          # online
        call = asyncio.create_task(q.call("mac_task", {}, timeout=3600))
        await asyncio.sleep(0)
        jobs = await q.poll(set(), wait=0.01)                  # the Mac took it ... but the answer never reached it
        assert len(jobs) == 1
        clock["t"] = 5
        await q.poll({jobs[0]["id"]}, wait=0.01)               # still listed as running: keeps waiting
        assert not call.done()
        clock["t"] = maclink.LOST_AFTER + 5
        await q.poll(set(), wait=0.01)                         # not listed any more: lost
        res = await asyncio.wait_for(call, 1)
        assert not res["ok"] and "lost" in res["error"]
    asyncio.run(go())


def test_a_job_nobody_answers_times_out():
    async def go():
        q = maclink.MacQueue()
        q.polling = 1
        res = await q.call("run", {}, timeout=0.05)
        assert not res["ok"] and "within" in res["error"]
        assert not q.jobs and not q.waiting                    # nothing left for a later poll
    asyncio.run(go())


# --- end to end: server Jarvis -> node agent -> Mac -> answer ------------------------------------

@pytest.fixture
def agent(monkeypatch):
    """A real node agent on a free port (no supervisor), with Jarvis's link and the Mac pointed at it."""
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "tok")
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    monkeypatch.setattr(maclink, "LOCAL_AGENT", base)
    monkeypatch.setattr(maclink, "_status", {"at": 0.0, "online": False})
    monkeypatch.setattr(cluster, "node_urls", lambda: {"namangan": base})
    monkeypatch.setattr(maclink, "POLL_WAIT", 2)
    return base, port


def test_a_server_tool_runs_on_the_mac_through_the_link(agent, monkeypatch):
    base, port = agent
    monkeypatch.setattr(tools, "IS_MAC", False)
    monkeypatch.setattr(maclink, "IS_MAC", False, raising=False)
    seen = []

    async def run(a):
        seen.append(a)
        return {"text": f"exit 0\n{a['script']} on the mac"}

    async def screenshot(a):
        return {"files": [{"name": "shot.png", "b64": base64.b64encode(b"PNG").decode()}]}

    async def go():
        server = uvicorn.Server(uvicorn.Config(node_agent.build_app(), host="127.0.0.1", port=port,
                                               log_level="warning", lifespan="off"))
        srv = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.02)
        try:
            assert not await maclink.available(fresh=True)                # the Mac isn't polling yet
            text = await tools.make_server("Telegram").call_tool("run_on_mac", {"script": "pmset -g batt"})
            assert "offline" in str(text)

            mac = asyncio.create_task(maclink.serve({"run": run, "screenshot": screenshot}))
            for _ in range(100):
                if await maclink.available(fresh=True):
                    break
                await asyncio.sleep(0.05)
            out = await tools.make_server("Telegram").call_tool("run_on_mac", {"script": "pmset -g batt"})
            assert "pmset -g batt on the mac" in str(out)
            assert seen == [{"script": "pmset -g batt", "language": "shell"}]

            path = await tools.take_screenshot("")                         # the Mac screen, saved here
            assert path.read_bytes() == b"PNG"

            res = await maclink.call("nope", timeout=10)
            assert not res["ok"] and "doesn't know" in res["error"]
            mac.cancel()
        finally:
            server.should_exit = True
            await srv
    asyncio.run(go())


def test_mac_project_requests_go_through_the_link_and_fail_loudly(monkeypatch):
    calls = []

    async def fake_call(op, timeout=60, **args):
        calls.append((op, args))
        if args["path"].startswith("/workers/status"):
            return {"ok": False, "error": "The Mac isn't connected"}
        return {"ok": True, "result": {"ok": True, "pid": 42}}

    monkeypatch.setattr(maclink, "call", fake_call)

    async def go():
        assert (await remote.start_remote_worker("mac", {"ref": "r1"}))["pid"] == 42
        with pytest.raises(RuntimeError):            # an unreachable Mac is never taken for a finished worker
            await remote.poll_remote_worker("mac", "r1", 0)
        assert await remote.sync_to_remote("mac", ["side_project/x"]) == ({}, [])
    asyncio.run(go())
    assert calls[0] == ("rpc", {"method": "POST", "path": "/workers/start", "payload": {"ref": "r1"}})


def test_worker_prompt_paths_become_the_target_nodes_own(tmp_path, monkeypatch):
    started = {}

    class P:
        pid = 7

    def popen(cmd, **kw):
        started["cmd"] = cmd
        return P()

    monkeypatch.setattr(node_agent.subprocess, "Popen", popen)
    monkeypatch.setattr(node_agent, "REMOTE_WORKERS", tmp_path / "rw.json")
    monkeypatch.setattr(node_agent, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(node_agent, "SHOTS", tmp_path / "shots")
    monkeypatch.setattr(node_agent.accounts, "claude_cli", lambda: "/bin/claude")
    res = node_agent.worker_start({"project": "P", "ref": "r1", "cwd": str(tmp_path), "engine": "claude",
                                   "home": "/home/namangan/dev/side_project/projects/jarvis",
                                   "prompt": "run /home/namangan/dev/side_project/projects/jarvis/scripts/heavy.py x"})
    assert res["ok"]
    prompt = started["cmd"][started["cmd"].index("-p") + 1]
    assert prompt == f"run {node_agent.HERE}/scripts/heavy.py x"
    assert "--settings" in started["cmd"]                     # the no-raw-Chrome hook, as for local workers


def test_node_local_files_are_not_synced_over_each_other():
    from pathlib import Path
    for name in ("remote_workers.json", "hosted_services.json", "cluster_standby"):
        assert state_sync._is_excluded_state_file(Path(name))


# --- scripts on a standby node reach the running Jarvis -------------------------------------------

def test_relay_target_is_here_without_a_cluster_or_when_jarvis_runs_here(monkeypatch):
    monkeypatch.setattr(relay, "_env", lambda: {})
    assert relay.target() == ""
    monkeypatch.setattr(relay, "_env", lambda: {"JARVIS_CLUSTER_TOKEN": "tok"})
    monkeypatch.setattr(relay, "runs_jarvis_here", lambda: True)
    assert relay.target() == ""


def test_relay_target_is_the_server_running_jarvis(monkeypatch):
    monkeypatch.setattr(relay, "_env", lambda: {"JARVIS_CLUSTER_TOKEN": "tok", "JARVIS_NODE_NAME": "mac", "JARVIS_PRIMARY": "namangan"})
    monkeypatch.setattr(relay, "runs_jarvis_here", lambda: False)
    monkeypatch.setattr(relay, "_cache", {"at": 0.0, "url": ""})
    asked = []

    def fake_req(url, tok, data=None, timeout=8):
        asked.append(url)
        return {"jarvis_running": "namangan" in url}

    monkeypatch.setattr(relay, "_request", fake_req)
    assert relay.target() == "https://node-namangan.sanjarbek17.uz"
    assert asked == ["https://node-namangan.sanjarbek17.uz/cluster/status"]

    # Even without JARVIS_PRIMARY in .env, namangan is queried first
    monkeypatch.setattr(relay, "_env", lambda: {"JARVIS_CLUSTER_TOKEN": "tok", "JARVIS_NODE_NAME": "mac"})
    monkeypatch.setattr(relay, "_cache", {"at": 0.0, "url": ""})
    asked.clear()
    assert relay.target() == "https://node-namangan.sanjarbek17.uz"
    assert asked == ["https://node-namangan.sanjarbek17.uz/cluster/status"]


def test_send_message_relays_when_active_jarvis_is_remote(monkeypatch):
    from scripts import send_message as send_msg
    monkeypatch.setattr(outbox, "jarvis_running", lambda: False)
    monkeypatch.setattr(relay, "target", lambda: "http://namangan.test")
    sent = []
    monkeypatch.setattr(outbox, "send", lambda **kw: sent.append(kw) or {"ok": True, "message_id": 9})
    assert send_msg.send_message(123, "hello") == 9
    assert sent == [{"text": "hello", "to": 123, "wait": 60}]


def test_standby_mark_counts_only_while_its_process_lives(tmp_path, monkeypatch):
    import os
    import time
    mark = tmp_path / "cluster_standby"
    monkeypatch.setattr(relay, "STANDBY", mark)
    assert not relay.standby_here()
    mark.write_text(json.dumps({"pid": os.getpid(), "at": time.time()}))
    assert relay.standby_here()
    mark.write_text(json.dumps({"pid": os.getpid(), "at": time.time() - 3600}))
    assert not relay.standby_here()


def test_a_file_sent_on_a_standby_node_is_sent_by_the_running_jarvis(tmp_path, monkeypatch):
    """send_file.py on the Mac as a standby: the file's bytes go to the active node, which queues them for its Jarvis."""
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "tok")
    client = TestClient(node_agent.build_app(), raise_server_exceptions=True)
    client.__enter__ = lambda *a: client
    headers = {"Authorization": "Bearer tok"}

    def post(url, path, data, timeout=60):            # relay.post, straight into the node agent app
        r = client.post(path, json=data, headers=headers)
        return r.json()

    monkeypatch.setattr(relay, "target", lambda: "http://namangan.test")
    monkeypatch.setattr(relay, "post", post)
    apk = tmp_path / "app.apk"
    apk.write_bytes(b"APK!")

    import threading

    def fake_jarvis():                                 # the active node's Jarvis sends what's in its outbox
        for _ in range(200):
            notes = list(outbox.OUTBOX.glob("*.json"))
            if notes:
                note = json.loads(notes[0].read_text())
                assert open(note["file"], "rb").read() == b"APK!" and note["caption"] == "new build"
                notes[0].with_suffix(".done").write_text(json.dumps({"ok": True, "message_id": 5}))
                notes[0].unlink()
                return
            threading.Event().wait(0.05)

    t = threading.Thread(target=fake_jarvis)
    t.start()
    res = outbox.send(file=apk, caption="new build", document=True, wait=10)
    t.join()
    assert res == {"ok": True, "message_id": 5}


def test_board_commands_on_a_standby_node_run_where_jarvis_runs(tmp_path, monkeypatch, capsys):
    from scripts import board as board_cli
    got = {}

    def post(url, path, data, timeout=60):
        got.update(path=path, **data)
        return {"ok": True, "rc": 0, "out": "abc12345\n", "err": ""}

    monkeypatch.setattr(relay, "post", post)
    text = tmp_path / "t.md"
    text.write_text("what to check")
    rc = board_cli.relayed(["add", "Jarvis", "Check it", "--text-file", str(text), "--queue"], "http://n.test")
    assert rc == 0 and capsys.readouterr().out == "abc12345\n"
    assert got == {"path": "/relay/board", "argv": ["add", "Jarvis", "Check it", "--text-file", "-", "--queue"],
                   "stdin": "what to check"}


def test_node_agent_runs_relayed_board_commands_without_relaying_again(monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, env=kw["env"], input=kw["input"])

        class R:
            returncode, stdout, stderr = 0, "ok\n", ""
        return R()

    monkeypatch.setattr(node_agent.subprocess, "run", run)
    res = node_agent.run_board_cli(["show", "abc"], "")
    assert res == {"ok": True, "rc": 0, "out": "ok\n", "err": ""}
    assert seen["cmd"][-2:] == ["show", "abc"] and seen["env"][relay.NO_RELAY] == "1"


def test_no_test_can_reach_the_real_mac_over_maclink(monkeypatch):
    """Ticket 3ffb0b28: tests on a server must never contact the live node agent or control the real Mac."""
    import httpx
    from core import appserver, macremote

    def fail_http(*a, **kw):
        raise AssertionError("tests must not make HTTP calls to the real node agent")

    monkeypatch.setattr(httpx, "AsyncClient", fail_http)
    monkeypatch.setattr(appserver, "IS_MAC", False)
    monkeypatch.setattr(maclink, "IS_MAC", False, raising=False)
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "any-token")

    assert maclink.LOCAL_AGENT == ""
    assert asyncio.run(maclink.available(fresh=True)) is False
    assert asyncio.run(appserver._the_mac()) is None
    assert asyncio.run(maclink.call("wake"))["ok"] is False
    err = asyncio.run(macremote.Linked().do_input({"action": "click", "x": 1, "y": 1}))
    assert "disabled" in err or "not" in err.lower()
