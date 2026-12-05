"""The primary server tells the Mac to update `dev` when a ticket finishes (ticket 3e3f28dd).

Namangan pushed its finished tickets to GitHub's dev and synced only the other server over SSH (gitsync.REMOTE_NODES),
never the Mac (the servers can't SSH to it), so the Mac's checkout stayed behind until someone pulled by hand. Now the
server sends the Mac a `follow_dev` link job right after its sync, and the Mac catches up once whenever its link
connects (for what finished while it was offline). No timed pull."""
import asyncio
import socket
import subprocess
from pathlib import Path

import pytest
import uvicorn

from core import cluster, codewatch, gitsync, maclink, macjobs
from scripts import node_agent


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, path: str, text: str) -> str:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)
    _git(repo, "add", "-A"), _git(repo, "commit", "-qm", f"change {path}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def nodes(tmp_path, monkeypatch):
    """A bare 'GitHub', the Mac's ~/dev/jarvis checkout on dev, and a server's clone that pushes to it."""
    seed = tmp_path / "seed"
    (seed / "core").mkdir(parents=True)
    _git(tmp_path, "init", "-q", "-b", "dev", str(seed))
    _git(seed, "config", "user.email", "t@t"), _git(seed, "config", "user.name", "t")
    (seed / "jarvis.py").write_text("x = 1\n")
    (seed / "core" / "macjobs.py").write_text("jobs = []\n")
    _git(seed, "add", "-A"), _git(seed, "commit", "-qm", "start")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))
    dev = tmp_path / "dev"
    mac, server = dev / "jarvis", tmp_path / "server"
    for d in (mac, server):
        d.parent.mkdir(parents=True, exist_ok=True)
        _git(tmp_path, "clone", "-q", "-b", "dev", str(origin), str(d))
        _git(d, "config", "user.email", "t@t"), _git(d, "config", "user.name", "t")
    monkeypatch.setattr(gitsync, "DEV", dev)
    monkeypatch.setattr(gitsync, "github_remote_url", lambda repo: "https://github.com/Sanjarbek17/jarvis.git")
    monkeypatch.setattr(gitsync, "reload_projects", lambda: False)
    monkeypatch.setattr(gitsync, "PROJECTS", {"Jarvis": {"folders": ["jarvis"]}})
    return mac, server


def _push(server: Path, path: str, text: str) -> str:
    sha = _commit(server, path, text)
    _git(server, "push", "-q", "origin", "dev")
    return sha


# --- the Mac's side: follow origin/dev, ff-only, leaving a worker's checkout alone ---------------------------------

def test_the_mac_checkout_fast_forwards_to_what_the_server_pushed(nodes):
    mac, server = nodes
    loaded = codewatch.head(mac)
    (mac / "jarvis.db").write_text("stray untracked file\n")      # the real checkout has these: they mustn't block it
    new = _push(server, "core/serverdocs.py", "docs = 1\n")
    assert gitsync.follow_dev(mac) == "pulled"
    assert codewatch.head(mac) == (new, "dev")
    assert codewatch.new_code(mac, loaded) == ["core/serverdocs.py"]   # the standby's reload-when-idle picks it up
    assert gitsync.follow_dev(mac) == "up_to_date"


def test_a_worker_using_the_mac_checkout_is_left_alone(nodes):
    mac, server = nodes
    before = codewatch.head(mac)[0]
    _push(server, "core/serverdocs.py", "docs = 1\n")

    (mac / "jarvis.py").write_text("x = 'being edited'\n")        # uncommitted work on dev
    assert gitsync.follow_dev(mac) == "dirty_skipped"
    assert codewatch.head(mac)[0] == before and "being edited" in (mac / "jarvis.py").read_text()
    _git(mac, "checkout", "-q", "--", "jarvis.py")

    gitdir = Path(_git(mac, "rev-parse", "--absolute-git-dir"))
    (gitdir / "MERGE_HEAD").write_text(before + "\n")              # a worker's merge half done
    assert gitsync.follow_dev(mac) == "git_busy"
    (gitdir / "MERGE_HEAD").unlink()

    _git(mac, "checkout", "-qb", "ticket-1")                       # a worker's own branch
    assert gitsync.follow_dev(mac) == "not_on_dev"
    assert _git(mac, "rev-parse", "dev") == before
    _git(mac, "checkout", "-q", "dev")


def test_a_diverged_dev_is_never_forced(nodes):
    mac, server = nodes
    _push(server, "core/a.py", "a = 1\n")
    mine = _commit(mac, "core/b.py", "b = 1\n")                    # merged on the Mac, not pushed yet
    assert gitsync.follow_dev(mac) == "diverged"
    assert codewatch.head(mac)[0] == mine


def test_only_folders_inside_dev_that_exist_here_are_followed(nodes, tmp_path):
    mac, server = nodes
    _push(server, "core/a.py", "a = 1\n")
    (mac / "app").mkdir()
    res = gitsync.follow_dev_folders(["jarvis", "jarvis/app", "../server", "missing"])
    assert res == {"jarvis": "pulled"}                              # one repo once; never outside ~/dev


def test_the_follow_dev_job_updates_the_project_checkout(nodes):
    mac, server = nodes
    new = _push(server, "core/macjobs.py", "jobs = ['docs']\n")
    job = macjobs.handlers(None, None)["follow_dev"]
    assert asyncio.run(job({"project": "Jarvis", "folders": ["jarvis"]})) == {"repos": {"jarvis": "pulled"}}
    assert codewatch.head(mac)[0] == new
    _push(server, "core/a.py", "a = 1\n")
    assert asyncio.run(job({"project": "Jarvis"})) == {"repos": {"jarvis": "pulled"}}   # folders from its own config


# --- the server's side: after its sync, tell the linked Mac ------------------------------------------------------

def test_a_finished_ticket_on_a_server_tells_the_mac(monkeypatch):
    told = []
    monkeypatch.setattr(gitsync, "auto_enabled", lambda: True)
    monkeypatch.setattr(gitsync, "sync_project", lambda project: [{"ok": True, "action": "existing"}])

    async def tell(project, folders=None):
        told.append(project)
    monkeypatch.setattr(gitsync, "tell_mac_to_follow", tell)
    asyncio.run(gitsync.auto_sync_project("Jarvis"))
    assert told == ["Jarvis"]

    told.clear()
    monkeypatch.setattr(gitsync, "sync_project", lambda project: [{"ok": False, "action": "error"}])
    asyncio.run(gitsync.auto_sync_project("Jarvis"))
    assert told == []                                               # nothing new reached GitHub


def test_the_mac_itself_and_an_unlinked_mac_send_no_job(monkeypatch):
    calls = []

    async def call(op, timeout=60, **args):
        calls.append(op)
        return {"ok": True}

    async def offline(fresh=False):
        return False
    monkeypatch.setattr(maclink, "call", call)
    monkeypatch.setattr(maclink, "available", offline)
    monkeypatch.setattr(gitsync, "IS_MAC", True)
    assert asyncio.run(gitsync.tell_mac_to_follow("Jarvis")) is None
    monkeypatch.setattr(gitsync, "IS_MAC", False)
    assert asyncio.run(gitsync.tell_mac_to_follow("Jarvis")) is None   # offline: it catches up when it connects
    assert calls == []


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def agent(monkeypatch):
    """A real node agent on a free port, with the server's link and the Mac pointed at it."""
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "tok")
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    monkeypatch.setattr(maclink, "LOCAL_AGENT", base)
    monkeypatch.setattr(maclink, "_status", {"at": 0.0, "online": False})
    monkeypatch.setattr(maclink, "IS_MAC", False)
    monkeypatch.setattr(gitsync, "IS_MAC", False)
    monkeypatch.setattr(cluster, "node_urls", lambda: {"namangan": base})
    monkeypatch.setattr(maclink, "POLL_WAIT", 2)
    return port


async def _with_agent(port: int, body):
    server = uvicorn.Server(uvicorn.Config(node_agent.build_app(), host="127.0.0.1", port=port,
                                           log_level="warning", lifespan="off"))
    srv = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    try:
        return await body()
    finally:
        server.should_exit = True
        await srv


async def _until(check, tries: int = 200):
    for _ in range(tries):
        if await check():
            return True
        await asyncio.sleep(0.05)
    return False


def test_the_server_sends_the_job_over_the_link_and_the_mac_pulls(nodes, agent):
    mac, server = nodes

    async def body():
        link = asyncio.create_task(maclink.serve({"follow_dev": macjobs.handlers(None, None)["follow_dev"]}))
        assert await _until(lambda: maclink.available(fresh=True))
        new = await asyncio.to_thread(_push, server, "core/macjobs.py", "jobs = ['docs']\n")
        res = await gitsync.tell_mac_to_follow("Jarvis")
        link.cancel()
        return new, res

    new, res = asyncio.run(_with_agent(agent, body))
    assert res["ok"] and res["repos"] == {"jarvis": "pulled"}
    assert codewatch.head(mac)[0] == new


def test_the_mac_catches_up_once_when_its_link_connects(nodes, agent):
    mac, server = nodes
    new = _push(server, "core/serverdocs.py", "docs = 1\n")        # finished while the Mac was offline
    ran = []

    async def catch_up():
        ran.append(await macjobs.catch_up())

    async def body():
        link = asyncio.create_task(maclink.serve({}, on_connect=catch_up))
        assert await _until(lambda: asyncio.sleep(0, bool(ran)))
        await asyncio.sleep(maclink.POLL_WAIT + 0.5)                # more polls: no second catch-up, no timer
        link.cancel()

    asyncio.run(_with_agent(agent, body))
    assert ran == [{"jarvis": "pulled"}]
    assert codewatch.head(mac)[0] == new


def test_two_servers_connecting_at_once_catch_up_once(nodes, monkeypatch):
    mac, server = nodes
    _push(server, "core/a.py", "a = 1\n")
    calls = []
    real = gitsync.follow_dev_all

    def slow():
        calls.append(1)
        import time
        time.sleep(0.2)
        return real()
    monkeypatch.setattr(gitsync, "follow_dev_all", slow)
    monkeypatch.setattr(macjobs, "_catching_up", asyncio.Lock())

    async def go():
        return await asyncio.gather(macjobs.catch_up(), macjobs.catch_up())

    first, second = asyncio.run(go())
    assert first == {"jarvis": "pulled"} and second is None and calls == [1]
