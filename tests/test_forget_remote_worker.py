"""Entries of workers that are gone leave remote_workers.json, whatever was unreachable when (3c3a37b2, ce881bd7)."""
import asyncio
import json
import os
import subprocess
import sys
import threading
import time

import pytest

from core import procid, runner
from scripts import node_agent, restart_namangan


@pytest.fixture
def node(tmp_path, monkeypatch):
    """This node's remote_workers.json: node(entries) writes it, node() reads it."""
    f = tmp_path / "remote_workers.json"
    monkeypatch.setattr(node_agent, "REMOTE_WORKERS", f)
    monkeypatch.setattr(node_agent, "_last_poll", {})

    def rw(entries=None):
        if entries is not None:
            f.write_text(json.dumps(entries))
        return json.loads(f.read_text())
    return rw


@pytest.fixture
def sleeper():
    """A live process in its own group, like a worker."""
    p = subprocess.Popen(["sleep", "60"], start_new_session=True)
    yield p
    p.kill()
    p.wait()


@pytest.fixture
def far(monkeypatch):
    """A fake node "far": far.up says if it can be reached, far.calls what it was told."""
    class Far:
        up, calls = True, []
    far = Far()
    far.calls = []

    def call(kind):
        async def fake(host, ref, remove_worktrees=True, pid=0, park=False):
            if not far.up:
                raise RuntimeError("unreachable")
            far.calls.append((kind, host, ref, pid) + (("park",) if park else ()))
            return {"ok": True, "kept": []}
        return fake

    async def available(host, fresh=False):
        return far.up
    monkeypatch.setattr(runner, "_remote_hosts", lambda: ("far",))
    monkeypatch.setattr(runner.remote, "cleanup_remote_worker", call("cleanup"))
    monkeypatch.setattr(runner.remote, "stop_remote_worker", call("stop"))
    monkeypatch.setattr(runner.remote, "node_available", available)
    return far


def old(**kw):
    return {"pid": 2 ** 30, "started": time.time() - 9 * 86400, "log": "/nowhere", "worktrees": [], **kw}


# --- the runner: a cleanup stays owed until the node confirmed it

def test_forget_tells_the_workers_node_and_only_a_remote_one(far):
    runner._set_worker("abc", {"pid": 7, "host": "far"})
    runner._forget_worker("abc", {"pid": 7, "host": "far"})
    runner._forget_worker("loc", {"pid": 8, "host": runner.NODE_NAME})
    assert runner._workers() == {}
    asyncio.run(runner._pay_owed())
    assert far.calls == [("cleanup", "far", "abc", 7)]
    assert runner._load_json(runner.FORGET) == {}


def test_cleanup_for_an_unreachable_node_is_sent_once_it_is_back(far):
    far.up = False
    runner._forget_worker("abc", {"pid": 7, "host": "far"})
    asyncio.run(runner._pay_owed())
    assert far.calls == [] and "far/abc" in json.loads(runner.FORGET.read_text())   # on disk: outlives a restart
    far.up = True
    asyncio.run(runner._pay_owed())
    asyncio.run(runner._pay_owed())
    assert far.calls == [("cleanup", "far", "abc", 7)]


def test_failed_stop_is_repeated_as_a_stop(far, monkeypatch):
    runner._owe_cleanup("far", "abc", 7, stop=True)
    far.up = False
    with pytest.raises(RuntimeError):
        asyncio.run(runner._release_remote("far", "abc", 7, True))
    far.up = True
    asyncio.run(runner._pay_owed())
    assert far.calls == [("stop", "far", "abc", 7)]


def test_nothing_is_sent_while_the_ticket_runs_there_again_or_for_a_removed_node(far):
    runner._owe_cleanup("far", "abc", 7)
    runner._owe_cleanup("gone-node", "xyz", 8)
    asyncio.run(runner._pay_owed(lambda host, ref: ref == "abc"))
    assert far.calls == [] and set(runner._load_json(runner.FORGET)) == {"far/abc"}


# --- the node: whose entry goes when

def test_node_drops_only_workers_that_are_gone(node, sleeper, tmp_path):
    fresh_log = tmp_path / "fresh.jsonl"
    fresh_log.write_text("{}")
    alive = {"pid": sleeper.pid, "born": procid.identity(sleeper.pid), "started": time.time() - 9 * 86400}
    node({"leftover": old(), "running": alive, "just-ended": old(log=str(fresh_log)), "asked": old(),
          "unwanted": old(log=str(fresh_log), unwanted=True), "again": old(prepared=time.time())})
    node_agent._last_poll["asked"] = time.time()
    assert sorted(node_agent.drop_gone_workers()) == ["leftover", "unwanted"]
    assert sorted(node()) == ["again", "asked", "just-ended", "running"]


def test_cleanup_of_a_running_worker_waits_for_its_end(node, sleeper):
    node({"abc": {"pid": sleeper.pid, "born": procid.identity(sleeper.pid), "started": time.time()}})
    assert node_agent.worker_cleanup("abc")["running"] is True
    assert sleeper.poll() is None and node_agent.drop_gone_workers() == [] and "abc" in node()
    sleeper.kill()
    sleeper.wait()
    assert node_agent.drop_gone_workers() == ["abc"] and node() == {}


def test_late_cleanup_spares_the_newer_worker_of_the_ticket(node, sleeper):
    entries = {"abc": {"pid": sleeper.pid, "born": procid.identity(sleeper.pid), "started": time.time()}}
    node(entries)
    assert node_agent.worker_cleanup("abc", stop_proc=True, pid=sleeper.pid + 1)["newer"] is True
    assert sleeper.poll() is None and node() == entries


def test_a_start_and_a_cleanup_at_once_dont_bring_the_entry_back(node):
    """The leak's other cause: both rewrite the whole file, so the start's older copy restored the cleaned entry."""
    node({f"done{i}": old() for i in range(20)})

    def start(i):
        with node_agent._workers_file() as workers:
            time.sleep(0.002)
            workers[f"new{i}"] = old()
    threads = [threading.Thread(target=start, args=(i,)) for i in range(20)]
    threads += [threading.Thread(target=node_agent.worker_cleanup, args=(f"done{i}",)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(node()) == sorted(f"new{i}" for i in range(20))


# --- a pid is not a worker: another process can have it now

def test_identity_survives_exec_and_ends_with_the_process():
    p = subprocess.Popen([sys.executable, "-c", "import os,time;time.sleep(.3);os.execvp('sleep',['sleep','30'])"])
    try:
        before = procid.identity(p.pid)
        time.sleep(1.2)
        assert before and procid.identity(p.pid) == before      # as when systemd-run becomes the worker
        assert abs(procid.started_at(p.pid) - time.time()) < 10
    finally:
        p.kill()
        p.wait()
    assert procid.identity(p.pid) == ""


@pytest.mark.parametrize("entry", [{"born": "another-boot:123"}, {"started": 1.0}], ids=["born", "old-entry"])
def test_a_reused_pid_is_no_worker_and_is_never_killed(entry, node, sleeper, monkeypatch, tmp_path):
    w = {"pid": sleeper.pid, "log": "/nowhere", **entry}
    node({"abc": w})
    assert node_agent.worker_status("abc")["alive"] is False
    assert node_agent.worker_cleanup("abc", stop_proc=True)["stopped"] is False
    assert node() == {}                                         # the entry goes, the stranger stays
    proc = runner.WorkerProc(sleeper.pid, entry=w)
    assert proc.returncode == 0
    proc.terminate()
    proc.force_kill()
    time.sleep(0.2)
    assert sleeper.poll() is None
    node({"abc": w})
    monkeypatch.setattr(restart_namangan, "REMOTE_WORKERS", tmp_path / "remote_workers.json")
    monkeypatch.setattr(restart_namangan, "WORKERS", tmp_path / "none.json")
    assert restart_namangan._tracked_worker_pid("abc") == 0     # so a restart doesn't wait for it either


def test_the_real_worker_is_recognised(node, sleeper):
    for w in ({"born": procid.identity(sleeper.pid)}, {"started": time.time()}):
        w["pid"] = sleeper.pid
        node({"abc": w})
        assert node_agent.worker_status("abc")["alive"] is True
        assert runner.WorkerProc(sleeper.pid, entry=w).returncode is None
    assert not procid.reused({"pid": os.getpid(), "started": time.time()})


# --- the node's agent must run the code that does all this

def test_node_agent_reloads_new_code_unless_it_would_hurt(node, sleeper, monkeypatch):
    from starlette.testclient import TestClient
    seen = {}

    async def watch(busy, stop=None, runtime=(), **kw):
        seen.update(busy=busy, stop=stop, runtime=runtime)

    async def tick(ops):
        return "off"
    monkeypatch.setattr(node_agent.codewatch, "reload_when_new_code", watch)
    monkeypatch.setattr(node_agent, "supervisor_tick", tick)
    node({"abc": {"pid": sleeper.pid, "born": procid.identity(sleeper.pid)}})
    jarvis_here, restarts = [False], []
    ops = node_agent.ClusterOps(node_name="far", is_jarvis_running=lambda: jarvis_here[0],
                                restart_node_agent=lambda: restarts.append(1))
    with TestClient(node_agent.build_app(ops)):
        assert "scripts/node_agent.py" in seen["runtime"] and "core" in seen["runtime"]
        assert seen["busy"]()                       # started inside our cgroup: it would die with us
        monkeypatch.setattr(node_agent, "_in_our_cgroup", lambda pid: False)
        assert not seen["busy"]()                   # in its own scope: it survives
        jarvis_here[0] = True
        assert seen["busy"]()
        seen["stop"]()
        assert restarts == [1]


def test_a_park_request_survives_an_unreachable_node(far):
    """The node was down when a stopped worker was released: the retry must still save its edits (ticket 6ddf2b28)."""
    runner._owe_cleanup("far", "abc", 7, stop=True, park=True)
    far.up = False
    with pytest.raises(RuntimeError):
        asyncio.run(runner._release_remote("far", "abc", 7, True, park=True))
    far.up = True
    asyncio.run(runner._pay_owed())
    assert far.calls == [("stop", "far", "abc", 7, "park")]
