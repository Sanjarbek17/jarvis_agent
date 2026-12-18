"""Namangan as the primary Jarvis node (ticket 757ea014): JARVIS_PRIMARY reorders the failover tiers,
the primary server takes Jarvis back from the Mac through its heartbeats, and the Mac waits as a standby."""
import asyncio
import json
from unittest.mock import AsyncMock

import httpx
from starlette.testclient import TestClient

from core import cluster
from scripts import node_agent
from tests.test_cluster_failover import _patch_cluster_dirs

URLS = {"andijon": "http://andijon.test", "namangan": "http://namangan.test"}


def test_tier_order_follows_jarvis_primary(monkeypatch):
    monkeypatch.delenv("JARVIS_PRIMARY", raising=False)
    assert cluster.tier_order() == ("namangan", "andijon", "mac")
    assert cluster.primary_node() == "namangan"
    assert cluster.is_primary("namangan")

    monkeypatch.setenv("JARVIS_PRIMARY", "Namangan")
    assert cluster.tier_order() == ("namangan", "andijon", "mac")
    assert cluster.primary_node() == "namangan"
    assert (cluster.tier_of("namangan"), cluster.tier_of("andijon"), cluster.tier_of("mac")) == (1, 2, 3)
    monkeypatch.setattr(cluster, "node_urls", lambda: dict(URLS))
    assert cluster.higher_peers("mac") == [("namangan", URLS["namangan"]), ("andijon", URLS["andijon"])]
    assert cluster.lower_peers("namangan") == [("andijon", URLS["andijon"])]
    assert cluster.higher_peers("andijon") == [("namangan", URLS["namangan"])]
    assert cluster.other_peers("andijon") == [("namangan", URLS["namangan"])]
    assert [n for n, _ in cluster.other_peers("mac")] == ["namangan", "andijon"]

    monkeypatch.setenv("JARVIS_PRIMARY", "andijon")
    assert cluster.tier_order() == ("andijon", "namangan", "mac")
    monkeypatch.setenv("JARVIS_PRIMARY", "mac")
    assert cluster.tier_order() == ("mac", "andijon", "namangan")
    assert cluster.is_primary("mac")
    monkeypatch.setenv("JARVIS_PRIMARY", "nonsense")
    assert cluster.tier_order() == ("namangan", "andijon", "mac")


def _ops(node, clock, running, **kw):
    return node_agent.ClusterOps(
        node_name=node, started_at=0.0, now=lambda: clock["t"],
        is_jarvis_running=lambda: running[node],
        start_jarvis=lambda: running.update({node: True}) or True,
        stop_jarvis=lambda: running.update({node: False}),
        check_internet=AsyncMock(return_value=True), has_session=lambda: True,
        **kw,
    )


def test_primary_namangan_reclaims_from_mac_through_heartbeats(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_PRIMARY", "namangan")
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "tok")
    monkeypatch.setattr(node_agent, "FAILBACK_DELAY", 0)
    monkeypatch.setattr(cluster, "node_urls", lambda: dict(URLS))
    _, state_dir, _ = _patch_cluster_dirs(monkeypatch, tmp_path / "nam", "namangan")
    monkeypatch.setattr(node_agent, "STATE", state_dir)
    clock, running = {"t": 1000.0}, {"namangan": False}
    ops = _ops("namangan", clock, running, fetch_peer_status=AsyncMock(return_value=None))
    headers = {"Authorization": "Bearer tok"}
    tick = node_agent.supervisor_tick
    monkeypatch.setattr(node_agent, "supervisor_tick", AsyncMock(return_value="off"))   # this test drives the ticks

    with TestClient(node_agent.build_app(ops)) as client:
        assert client.get("/cluster/status", headers=headers).json()["primary"] == "namangan"
        # the Mac covered for Namangan and still heartbeats: no start yet, ask it to hand back
        hb = client.post("/cluster/heartbeat", json={"holder": "mac", "tier": 3}, headers=headers).json()
        assert hb["need_yield"] is False
        assert asyncio.run(tick(ops)) == "reclaiming"
        assert running["namangan"] is False
        hb = client.post("/cluster/heartbeat", json={"holder": "mac", "tier": 3}, headers=headers).json()
        assert hb["need_yield"] is True and hb["reclaim"] is True and hb["active_holder"] == "namangan"

        # the Mac hands its state back, then releases the lease
        _patch_cluster_dirs(monkeypatch, tmp_path / "macsrc", "mac")
        (cluster.STATE / "note.txt").write_text("made on the mac")
        blob, _ = cluster.pack_state(seq=5, state_ts=1000.0)
        _patch_cluster_dirs(monkeypatch, tmp_path / "nam", "namangan")
        assert client.post("/cluster/sync", content=blob, headers={**headers, "X-Cluster-Holder": "mac"}).status_code == 200
        assert (state_dir / "note.txt").read_text() == "made on the mac"
        client.post("/cluster/heartbeat", json={"holder": "mac", "tier": 3, "released": True}, headers=headers)
        assert cluster.load_lease()["active_holder"] == ""

        clock["t"] += 10
        assert asyncio.run(tick(ops)) == "promoted"
        assert running["namangan"] is True
        assert cluster.load_lease()["reclaim_at"] == 0.0
        assert asyncio.run(tick(ops)) == "holding-active"


def test_primary_namangan_starts_at_once_and_reclaim_times_out(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_PRIMARY", "namangan")
    monkeypatch.setattr(node_agent, "FAILBACK_DELAY", 0)
    monkeypatch.setattr(cluster, "node_urls", lambda: dict(URLS))
    _patch_cluster_dirs(monkeypatch, tmp_path / "nam", "namangan")
    clock, running = {"t": 10.0}, {"namangan": False}
    ops = _ops("namangan", clock, running, fetch_peer_status=AsyncMock(return_value=None))
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "promoted"     # no boot grace for the primary

    # a Mac that never answers the reclaim: its lease runs out and Namangan starts anyway
    running["namangan"] = False
    lease = cluster.load_lease()
    lease["active_holder"], lease["last_seen"]["mac"] = "mac", clock["t"]
    cluster.save_lease(lease)
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "reclaiming"
    clock["t"] += cluster.LEASE_TTL + 1
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "promoted"


def test_andijon_is_second_behind_namangan(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_PRIMARY", "namangan")
    monkeypatch.setattr(node_agent, "FAILBACK_DELAY", 0)
    monkeypatch.setattr(cluster, "node_urls", lambda: dict(URLS))
    monkeypatch.setattr(node_agent, "BOOT_GRACE", 90)
    _patch_cluster_dirs(monkeypatch, tmp_path / "and", "andijon")
    clock, running = {"t": 1000.0}, {"andijon": False}
    peer = {"st": {"jarvis_running": True, "active_holder": "namangan", "ages": {}}}
    ops = _ops("andijon", clock, running, fetch_peer_status=AsyncMock(side_effect=lambda u: peer["st"]))

    lease = cluster.load_lease()
    lease["last_seen"]["namangan"] = 950.0
    cluster.save_lease(lease)
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "wait-namangan"
    clock["t"] = 950.0 + cluster.LEASE_TTL + 1
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "namangan-active-on-peer"
    # the Mac heartbeats here while it covers; Andijon (tier 2) still doesn't wait on it
    peer["st"] = None
    lease = cluster.load_lease()
    lease["last_seen"]["mac"] = clock["t"]
    cluster.save_lease(lease)
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "promoted"


def _mock_transport(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient
    monkeypatch.setattr(cluster.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))


def test_mac_hands_back_when_primary_reclaims(tmp_path, monkeypatch):
    async def _run():
        monkeypatch.setenv("JARVIS_PRIMARY", "namangan")
        monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "tok")
        monkeypatch.setattr(cluster, "node_urls", lambda: dict(URLS))
        monkeypatch.setattr(cluster, "SLEEP_CHECK_EVERY", 0.01)
        monkeypatch.setattr(cluster, "HEARTBEAT_EVERY", 0)
        monkeypatch.setattr(cluster, "_state_sync_loop", AsyncMock())
        monkeypatch.setattr(cluster, "_file_sync_loop", AsyncMock())
        _patch_cluster_dirs(monkeypatch, tmp_path / "mac", "mac")
        (cluster.STATE / "note.txt").write_text("latest")
        calls = []

        def handler(req: httpx.Request) -> httpx.Response:
            host, path = req.url.host, req.url.path
            calls.append((host, path))
            if path == "/cluster/heartbeat":
                body = json.loads(req.content)
                if host == "namangan.test" and not body.get("released"):
                    return httpx.Response(200, json={"ok": True, "need_yield": True, "reclaim": True,
                                                     "active_holder": "namangan"})
                return httpx.Response(200, json={"ok": True, "need_yield": False})
            if path == "/cluster/files/manifest":
                return httpx.Response(200, json={"files": {}})
            return httpx.Response(200, json={"ok": True})

        _mock_transport(monkeypatch, handler)
        lost = []
        await asyncio.wait_for(cluster.heartbeat_loop(AsyncMock(side_effect=lambda r: lost.append(r))), 5)
        assert lost and "namangan" in lost[0]
        nam = [p for h, p in calls if h == "namangan.test"]
        assert nam.index("/cluster/sync") < len(nam) - 1 and nam[-1] == "/cluster/heartbeat"
        assert ("andijon.test", "/cluster/heartbeat") in calls       # the Mac heartbeats to every server

    asyncio.run(_run())


def test_mac_waits_as_standby_then_takes_over(tmp_path, monkeypatch):
    async def _run():
        monkeypatch.setenv("JARVIS_PRIMARY", "namangan")
        monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "tok")
        monkeypatch.setattr(cluster, "node_urls", lambda: dict(URLS))
        monkeypatch.setattr(cluster, "check_internet", AsyncMock(return_value=True))
        monkeypatch.setattr(cluster, "pull_files_from", AsyncMock(return_value=0))

        _patch_cluster_dirs(monkeypatch, tmp_path / "src", "namangan")
        (cluster.STATE / "board_note.txt").write_text("from namangan")
        blob, _ = cluster.pack_state(seq=3, state_ts=500.0)
        _, mac_state, _ = _patch_cluster_dirs(monkeypatch, tmp_path / "mac", "mac")

        clock = {"t": 0.0}
        up = {"namangan": True}
        seen_standby = []

        def handler(req: httpx.Request) -> httpx.Response:
            host, path = req.url.host.split(".")[0], req.url.path
            if path == "/cluster/status":
                seen_standby.append((mac_state / cluster.STANDBY_NAME).exists())
                clock["t"] += 100
                if host == "namangan" and up["namangan"]:
                    if clock["t"] > 400:
                        up["namangan"] = False            # Namangan goes down after a while
                    return httpx.Response(200, json={"jarvis_running": True, "server_authored_ts": 500.0})
                if host == "andijon":
                    return httpx.Response(200, json={"jarvis_running": False})
                return httpx.Response(503)
            if path == "/cluster/state":
                return httpx.Response(200, content=blob)
            return httpx.Response(404)

        _mock_transport(monkeypatch, handler)
        why = await asyncio.wait_for(cluster.wait_while_standby(poll=0, clock=lambda: clock["t"]), 5)
        assert "no higher-priority node" in why
        assert all(seen_standby)
        assert not (mac_state / cluster.STANDBY_NAME).exists()
        assert (mac_state / "board_note.txt").read_text() == "from namangan"     # warm standby pulled state
        assert clock["t"] - 500 >= cluster.LEASE_TTL

        monkeypatch.setenv("JARVIS_PRIMARY", "mac")
        assert await cluster.wait_while_standby(poll=0) == ""

    asyncio.run(_run())


def test_primary_refuses_yield_from_lower_tier_requester(tmp_path, monkeypatch):
    _patch_cluster_dirs(monkeypatch, tmp_path, "namangan")
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "tok")
    monkeypatch.setenv("JARVIS_PRIMARY", "namangan")
    clock = {"t": 100.0}
    running = {"namangan": True}
    client = TestClient(node_agent.build_app(_ops("namangan", clock, running)))
    headers = {"Authorization": "Bearer tok"}

    denied = client.post("/cluster/yield", json={"requester": "andijon"}, headers=headers)
    assert denied.status_code == 409
    assert denied.json()["error"] == "higher_priority_active"
    assert running["namangan"] is True


def test_primary_waits_for_failback_stabilization_before_reclaiming(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_PRIMARY", "namangan")
    monkeypatch.setattr(cluster, "node_urls", lambda: dict(URLS))
    monkeypatch.setattr(node_agent, "FAILBACK_DELAY", 300)
    _patch_cluster_dirs(monkeypatch, tmp_path / "nam", "namangan")
    clock, running = {"t": 1000.0}, {"namangan": False}
    inet = {"up": True}
    yielded = []

    async def check_inet():
        return inet["up"]

    async def fetch_peer(url):
        if url == URLS["andijon"]:
            return {"jarvis_running": True, "active_holder": "andijon"}
        return None

    async def yield_peer(url):
        yielded.append(url)
        return True

    ops = _ops(
        "namangan",
        clock,
        running,
        fetch_peer_status=fetch_peer,
        yield_and_pull_peer=yield_peer,
    )
    ops.check_internet = check_inet

    assert asyncio.run(node_agent.supervisor_tick(ops)) == "failback-stabilizing"
    assert not running["namangan"] and not yielded

    clock["t"] += 200
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "failback-stabilizing"

    # A brief internet drop resets the stabilization timer
    inet["up"] = False
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "no-internet"
    assert cluster.load_lease()["failback_since"] == 0.0

    inet["up"] = True
    clock["t"] += 10
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "failback-stabilizing"
    clock["t"] += 299
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "failback-stabilizing"
    clock["t"] += 1
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "promoted"
    assert running["namangan"] is True
    assert yielded == [URLS["andijon"]]


def test_primary_resets_failback_timer_when_internet_drops_even_with_stale_peers(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_CLUSTER_NODES", "satira,madaniyat,namangan,andijon")
    monkeypatch.setenv("JARVIS_PRIMARY", "satira")
    urls = {"satira": "http://satira.test", "madaniyat": "http://madaniyat.test"}
    monkeypatch.setattr(cluster, "node_urls", lambda: dict(urls))
    monkeypatch.setattr(node_agent, "FAILBACK_DELAY", 300)
    _patch_cluster_dirs(monkeypatch, tmp_path / "sat", "satira")

    clock, running = {"t": 1000.0}, {"satira": False}
    inet = {"up": True}
    peer = {"st": {"jarvis_running": True, "active_holder": "madaniyat"}}

    async def check_inet():
        return inet["up"]

    ops = _ops("satira", clock, running, fetch_peer_status=AsyncMock(side_effect=lambda u: peer["st"]))
    ops.check_internet = check_inet

    assert asyncio.run(node_agent.supervisor_tick(ops)) == "failback-stabilizing"
    clock["t"] += 150
    inet["up"] = False
    peer["st"] = None
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "no-internet"
    assert cluster.load_lease()["failback_since"] == 0.0

    inet["up"] = True
    peer["st"] = {"jarvis_running": True, "active_holder": "madaniyat"}
    clock["t"] += 200
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "failback-stabilizing"
    peer["st"] = None
    clock["t"] += 50
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "failback-stabilizing"
    assert not running["satira"]


def test_stale_reclaim_at_cleared_on_non_primary_and_expired(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_CLUSTER_NODES", "satira,madaniyat,namangan,andijon")
    monkeypatch.setenv("JARVIS_PRIMARY", "satira")
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "tok")
    urls = {
        "satira": "http://satira.test",
        "madaniyat": "http://madaniyat.test",
        "namangan": "http://namangan.test",
        "andijon": "http://andijon.test",
    }
    monkeypatch.setattr(cluster, "node_urls", lambda: dict(urls))
    monkeypatch.setattr(node_agent, "supervisor_tick", AsyncMock(return_value="off"))
    _, state_dir, _ = _patch_cluster_dirs(monkeypatch, tmp_path / "nam", "namangan")
    monkeypatch.setattr(node_agent, "STATE", state_dir)

    lease = cluster.default_lease()
    lease["reclaim_at"] = 100.0
    cluster.save_lease(lease)

    clock, running = {"t": 1000.0}, {"namangan": False}
    headers = {"Authorization": "Bearer tok"}
    with TestClient(node_agent.build_app(_ops("namangan", clock, running))) as client:
        hb = client.post("/cluster/heartbeat", json={"holder": "andijon", "tier": 4}, headers=headers).json()
        assert hb["need_yield"] is False and "reclaim" not in hb
        assert cluster.load_lease()["reclaim_at"] == 0.0

    _patch_cluster_dirs(monkeypatch, tmp_path / "sat", "satira")
    monkeypatch.setattr(node_agent, "STATE", tmp_path / "sat" / "var" / "state")
    lease = cluster.default_lease()
    lease["reclaim_at"] = 100.0
    cluster.save_lease(lease)
    with TestClient(node_agent.build_app(_ops("satira", clock, {"satira": False}))) as client:
        hb = client.post("/cluster/heartbeat", json={"holder": "madaniyat", "tier": 2}, headers=headers).json()
        assert hb["need_yield"] is False and "reclaim" not in hb
        assert cluster.load_lease()["reclaim_at"] == 0.0


def test_primary_without_session_clears_reclaim_and_never_reclaims(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_CLUSTER_NODES", "satira,madaniyat,namangan,andijon")
    monkeypatch.setenv("JARVIS_PRIMARY", "satira")
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "tok")
    urls = {"satira": "http://satira.test", "madaniyat": "http://madaniyat.test"}
    monkeypatch.setattr(cluster, "node_urls", lambda: dict(urls))
    _, state_dir, _ = _patch_cluster_dirs(monkeypatch, tmp_path / "sat", "satira")
    monkeypatch.setattr(node_agent, "STATE", state_dir)

    clock, running = {"t": 1000.0}, {"satira": False}
    lease = cluster.default_lease()
    lease["active_holder"] = "mac"
    lease["last_seen"]["mac"] = 990.0
    lease["reclaim_at"] = 995.0
    lease["failback_since"] = 950.0
    cluster.save_lease(lease)

    ops = _ops("satira", clock, running, fetch_peer_status=AsyncMock(return_value=None))
    ops.has_session = lambda: False
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "missing-session"
    saved = cluster.load_lease()
    assert saved["reclaim_at"] == 0.0 and saved["failback_since"] == 0.0

    # Even if reclaim_at were set, /cluster/heartbeat refuses reclaim without a session
    saved["reclaim_at"] = 995.0
    cluster.save_lease(saved)
    monkeypatch.setattr(node_agent, "supervisor_tick", AsyncMock(return_value="off"))
    with TestClient(node_agent.build_app(ops)) as client:
        hb = client.post("/cluster/heartbeat", json={"holder": "madaniyat", "tier": 2},
                         headers={"Authorization": "Bearer tok"}).json()
        assert hb["need_yield"] is False and "reclaim" not in hb
        assert cluster.load_lease()["reclaim_at"] == 0.0
