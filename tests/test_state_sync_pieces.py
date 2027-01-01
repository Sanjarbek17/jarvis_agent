"""The standby copies get only the changed pieces of the state, each server at its own pace (ticket 0c7a5874)."""
import asyncio
import os
import sqlite3
from unittest.mock import AsyncMock

import httpx
import pytest

from core import cluster, state_sync
from scripts import node_agent
from tests.test_cluster_failover import _patch_cluster_dirs


@pytest.fixture
def nodes(tmp_path, monkeypatch, no_supervisor):
    """on(name) switches the module to that server's folders; app is the standby's node agent."""
    monkeypatch.setenv("JARVIS_PRIMARY", "mac")
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "tok")
    no_supervisor()

    def on(name):
        _, state, cfg = _patch_cluster_dirs(monkeypatch, tmp_path / name, name)
        monkeypatch.setattr(node_agent, "STATE", state)
        return state, cfg

    state, cfg = on("mac")
    (state / "big.bin").write_bytes(os.urandom(1_500_000))
    (state / "note.txt").write_text("one")
    (state / "empty.txt").write_text("")
    (cfg / "projects.json").write_text('{"Blog": {}}')
    con = sqlite3.connect(state / "boards.db")
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x BLOB)")
    con.executemany("INSERT INTO t (x) VALUES (?)", [(os.urandom(900),) for _ in range(2000)])
    con.commit()
    con.close()
    on("andijon")
    running = {"active": False}
    ops = node_agent.ClusterOps(
        node_name="andijon", started_at=0.0, now=lambda: 1200.0,
        is_jarvis_running=lambda: running["active"], start_jarvis=lambda: True, stop_jarvis=lambda: None,
        check_internet=AsyncMock(return_value=True))
    return on, node_agent.build_app(ops), running


class Line(httpx.AsyncBaseTransport):
    """The network to the standby: counts what goes over it, and can break or lack the new endpoints."""
    def __init__(self, app):
        self.inner, self.sent, self.fail_after, self.old = httpx.ASGITransport(app=app), [], None, False

    async def handle_async_request(self, req):
        path = req.url.path
        if self.old and path != "/cluster/sync":
            return httpx.Response(404, text="Not Found")
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise httpx.ReadTimeout("")
        self.sent.append((path, len(req.content)))
        req.headers["X-Cluster-Holder"] = "mac"      # both ends share one process here, and its NODE_NAME
        return await self.inner.handle_async_request(req)

    @property
    def size(self):
        return sum(n for _, n in self.sent)


def _snapshot(on, seq):
    on("mac")
    out = state_sync.snapshot_state(cluster.NODE_NAME, cluster.tier_of(), seq, 1000.0 + seq)
    on("andijon")
    return out


async def _push(line, snap):
    async with httpx.AsyncClient(transport=line) as c:
        return await state_sync.push_state(c, "http://a.test", *snap, cluster.auth_headers())


def test_only_the_change_is_sent_after_the_first_copy(nodes):
    on, app, _ = nodes
    line = Line(app)
    assert asyncio.run(_push(line, _snapshot(on, 1)))
    assert line.size > 2_000_000
    assert max(n for _, n in line.sent) <= state_sync.STATE_UPLOAD_BYTES + 20_000      # no request is big

    src, _ = on("mac")
    (src / "note.txt").write_text("two")
    con = sqlite3.connect(src / "boards.db")
    con.execute("UPDATE t SET x='changed' WHERE id=700")
    con.commit()
    con.close()
    line.sent.clear()
    assert asyncio.run(_push(line, _snapshot(on, 2)))
    assert line.size < 100_000

    dst, cfg = on("andijon")
    assert (dst / "note.txt").read_text() == "two" and (dst / "empty.txt").read_text() == ""
    assert (dst / "big.bin").read_bytes() == (src / "big.bin").read_bytes()
    assert sqlite3.connect(dst / "boards.db").execute("SELECT x FROM t WHERE id=700").fetchone() == ("changed",)
    assert "Blog" in (cfg / "projects.json").read_text()
    lease = cluster.load_lease()
    assert (lease["state_seq"], lease["state_ts"], lease["active_holder"]) == (2, 1002.0, "mac")
    used = {b for ids in _snapshot(on, 2)[0]["files"].values() for b in ids}
    assert {p.name for p in state_sync._blocks_dir().iterdir()} == used                # old pieces are dropped


def test_a_push_that_breaks_off_continues_where_it_stopped(nodes):
    on, app, _ = nodes
    snap, line = _snapshot(on, 1), Line(app)
    line.fail_after = 6
    with pytest.raises(httpx.ReadTimeout):
        asyncio.run(_push(line, snap))
    first = line.size
    assert not (cluster.STATE / "note.txt").exists()          # nothing half-applied
    line.sent.clear()
    line.fail_after = None
    assert asyncio.run(_push(line, snap))
    total = sum(len(c) for c in state_sync.pack_blocks(list(snap[1]), snap[1]))
    assert first > 1_000_000 and line.size < total - 900_000
    assert (cluster.STATE / "note.txt").read_text() == "one"


def test_a_damaged_piece_is_sent_again(nodes):
    on, app, _ = nodes
    snap, line = _snapshot(on, 1), Line(app)
    assert asyncio.run(_push(line, snap))
    next(state_sync._blocks_dir().iterdir()).write_bytes(b"broken")
    assert asyncio.run(_push(line, snap))
    assert (cluster.STATE / "big.bin").stat().st_size == 1_500_000


def test_a_peer_on_older_code_gets_the_whole_archive(nodes, monkeypatch):
    on, app, _ = nodes
    line = Line(app)
    line.old = True
    snap = _snapshot(on, 1)
    on("mac")
    pack = state_sync.pack_state(cluster.NODE_NAME, cluster.tier_of(), 1, 1001.0)
    on("andijon")
    monkeypatch.setattr(state_sync, "pack_state", lambda *a: pack)
    assert asyncio.run(_push(line, snap))
    assert (cluster.STATE / "note.txt").read_text() == "one"


def test_a_peer_that_runs_jarvis_refuses(nodes):
    on, app, running = nodes
    running["active"] = True
    assert asyncio.run(_push(Line(app), _snapshot(on, 1))) is False
    assert not (cluster.STATE / "note.txt").exists()


def test_plan_needs_the_token_and_clean_piece_ids(nodes):
    _, app, _ = nodes

    async def _run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://a.test") as c:
            return [(await c.post(p, content=b"x")).status_code for p in ("/cluster/sync/plan", "/cluster/sync/blocks")]
    assert asyncio.run(_run()) == [401, 401]
    with pytest.raises(ValueError):
        state_sync.missing_blocks({"files": {"state/x": ["../../etc/passwd"]}})


def test_one_stuck_server_does_not_hold_back_the_others(nodes, monkeypatch):
    on, _, _ = nodes
    src, _ = on("mac")
    monkeypatch.setattr(cluster, "HEARTBEAT_EVERY", 0)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(cluster.asyncio, "sleep", lambda s: real_sleep(0.01))
    got, cancelled = [], []

    async def push(client, url, plan, blocks, headers):
        if url == "stuck":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(url)
                raise
        got.append((src / "note.txt").read_text())
        return True
    monkeypatch.setattr(state_sync, "push_state", push)

    async def _run():
        task = asyncio.create_task(cluster._state_sync_loop([("a", "stuck"), ("b", "ok")], {"seq": 0}))
        for text in ("two", "three"):
            (src / "note.txt").write_text(text)
            for _ in range(200):
                await real_sleep(0.01)
                if text in got:
                    break
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    asyncio.run(_run())
    assert got[-1] == "three" and got.count("three") == 1      # unchanged state isn't sent again
    assert cancelled == ["stuck"]                              # no push outlives the loop (hand_back relies on it)
