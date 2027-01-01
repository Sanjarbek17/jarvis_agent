"""Multi-server fleet configuration via config/nodes.json (ticket 3064ef92)."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from core import board, cluster, config, gitsync, localboard, relay, remote, runner, serverdocs, state_sync
from scripts import node_agent


@pytest.fixture(autouse=True)
def _no_failover_file(tmp_path, monkeypatch):
    monkeypatch.setattr(cluster, "FAILOVER_FILE", tmp_path / "no-failover.json")


def _write_nodes(tmp_path, monkeypatch, data: dict):
    nodes_file = tmp_path / "nodes.json"
    nodes_file.write_text(json.dumps(data))
    monkeypatch.setattr(config, "NODES_FILE", nodes_file)
    monkeypatch.setattr(config, "NODES", {})
    monkeypatch.setattr(config, "_nodes", {"mtime": 0.0})
    config.reload_nodes()
    return nodes_file


def test_nodes_json_config_and_madaniyat_user_home(tmp_path, monkeypatch):
    _write_nodes(tmp_path, monkeypatch, {
        "satira": {"url": "https://node-satira.sanjarbek17.uz", "user": "satira", "home": "/home/satira", "ram_gb": 31, "tunnel_id": "tid-sat"},
        "madaniyat": {"url": "https://node-madaniyat.sanjarbek17.uz", "user": "ubuntu", "home": "/home/ubuntu", "ram_gb": 15, "tunnel_id": "tid-mad"},
        "namangan": {"url": "https://node-namangan.sanjarbek17.uz", "user": "namangan", "home": "/home/namangan", "ram_gb": 31},
        "disabled_box": {"url": "https://node-off.sanjarbek17.uz", "enabled": False},
    })

    assert config.remote_hosts() == ("satira", "madaniyat", "namangan")
    assert config.node_user("madaniyat") == "ubuntu"
    assert config.node_home("madaniyat") == "/home/ubuntu"
    assert config.node_ram_gb("madaniyat") == 15
    assert config.node_ssh_host("madaniyat") == "madaniyat"
    assert remote._tunnel_id("madaniyat") == "tid-mad"

    monkeypatch.setenv("JARVIS_PRIMARY", "satira")
    assert config.default_host() == "satira"
    assert cluster.tier_order() == ("satira", "madaniyat", "namangan", "mac")
    assert cluster.primary_node() == "satira"

    monkeypatch.setenv("JARVIS_PRIMARY", "madaniyat")
    assert cluster.tier_order() == ("madaniyat", "satira", "namangan", "mac")

    monkeypatch.setenv("JARVIS_PRIMARY", "mac")
    assert cluster.tier_order() == ("mac", "satira", "madaniyat", "namangan")

    urls = cluster.node_urls()
    assert urls["satira"] == "https://node-satira.sanjarbek17.uz"
    assert urls["madaniyat"] == "https://node-madaniyat.sanjarbek17.uz"
    assert "disabled_box" not in urls

    lease = cluster.default_lease()
    assert set(["satira", "madaniyat", "namangan", "mac"]).issubset(lease["last_seen"])


def test_relay_reads_nodes_json_and_env_overrides(tmp_path, monkeypatch):
    nodes_file = _write_nodes(tmp_path, monkeypatch, {
        "satira": {"url": "https://node-satira.sanjarbek17.uz"},
        "madaniyat": {"url": "https://node-madaniyat.sanjarbek17.uz"},
    })
    monkeypatch.setattr(relay, "NODES_FILE", nodes_file)
    urls = relay.server_urls({"JARVIS_SATIRA_URL": "https://custom-satira.example/"})
    assert urls["satira"] == "https://custom-satira.example"
    assert urls["madaniyat"] == "https://node-madaniyat.sanjarbek17.uz"


def test_board_runner_gitsync_and_serverdocs_accept_new_servers(tmp_path, monkeypatch):
    _write_nodes(tmp_path, monkeypatch, {
        "satira": {"url": "https://node-satira.sanjarbek17.uz", "user": "satira", "home": "/home/satira", "ram_gb": 31},
        "madaniyat": {"url": "https://node-madaniyat.sanjarbek17.uz", "user": "ubuntu", "home": "/home/ubuntu", "ram_gb": 15},
    })
    assert board.clean_host("madaniyat") == "madaniyat"
    assert board.clean_host("satira") == "satira"
    monkeypatch.setattr(gitsync, "NODE_NAME", "mac")      # a node never syncs to itself, and tests run on satira too
    assert gitsync.target_nodes() == ("satira", "madaniyat")

    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    monkeypatch.setattr(localboard, "_ready", set())
    monkeypatch.setitem(config.PROJECTS, "Theater", {"folders": [], "local": True, "host": "namangan"})
    monkeypatch.setattr(config, "reload_projects", lambda: None)
    monkeypatch.setattr(board, "project_host", config.project_host)

    t = localboard.add_ticket("Theater", "Deploy check", "check")
    note = runner._remote_worker_note(localboard.get(t.ref), "madaniyat")
    assert "/home/ubuntu/dev/side_project/projects/jarvis" in note
    assert "15 GB RAM" in note

    async def _resolve():
        r = runner.Runner(AsyncMock())
        monkeypatch.setattr(runner, "IS_MAC", True)
        monkeypatch.setattr(runner, "NODE_NAME", "mac")
        monkeypatch.setattr(remote, "node_available", AsyncMock(side_effect=lambda h, fresh=False: h == "madaniyat"))
        return await r._resolve_host(localboard.get(t.ref))

    assert asyncio.run(_resolve()) == "madaniyat"

    # serverdocs.sync_once picks up nodes.json hosts dynamically when hosts=None
    seen_hosts = []
    drive_dir = tmp_path / "Drive"
    drive_dir.mkdir()
    monkeypatch.setattr(serverdocs, "drive_root", lambda: drive_dir)
    monkeypatch.setattr(serverdocs, "_load", lambda: {})
    monkeypatch.setattr(serverdocs, "_save", lambda data: None)
    monkeypatch.setattr(serverdocs, "sync_host", lambda rem, root, base, cache: (seen_hosts.append(rem.host) or {}, {}))
    monkeypatch.setattr(serverdocs, "sync_skills", lambda rem, skills: 0)
    serverdocs.sync_once(make_remote=lambda h: serverdocs.Remote(h, argv_prefix=["true"]))
    assert seen_hosts == ["satira", "madaniyat"]


def test_cluster_pack_and_unpack_syncs_nodes_json(tmp_path, monkeypatch):
    src_cfg = tmp_path / "src_cfg"
    src_cfg.mkdir()
    (src_cfg / "nodes.json").write_text('{"madaniyat":{"url":"https://node-madaniyat.sanjarbek17.uz"}}')

    src_here = tmp_path / "src_here"
    (src_here / "config").mkdir(parents=True)
    (src_here / "config" / "nodes.json").write_text((src_cfg / "nodes.json").read_text())

    monkeypatch.setattr(state_sync, "HERE", src_here)
    monkeypatch.setattr(cluster, "STATE", tmp_path / "src_state")
    monkeypatch.setattr(state_sync, "STATE", tmp_path / "src_state")
    monkeypatch.setattr(state_sync, "VAR", tmp_path / "src_var")
    (tmp_path / "src_state").mkdir()
    (tmp_path / "src_var").mkdir()
    blob, _ = state_sync.pack_state(cluster.NODE_NAME, cluster.tier_of(), seq=1, state_ts=100.0)

    dst_here = tmp_path / "dst_here"
    (dst_here / "config").mkdir(parents=True)
    monkeypatch.setattr(state_sync, "HERE", dst_here)
    monkeypatch.setattr(cluster, "STATE", tmp_path / "dst_state")
    monkeypatch.setattr(state_sync, "STATE", tmp_path / "dst_state")
    monkeypatch.setattr(state_sync, "VAR", tmp_path / "dst_var")
    (tmp_path / "dst_state").mkdir()
    (tmp_path / "dst_var").mkdir()
    from core import accounts
    monkeypatch.setattr(accounts, "apply_claude_token", lambda: False)

    state_sync.unpack_state(blob)
    assert json.loads((dst_here / "config" / "nodes.json").read_text())["madaniyat"]["url"] == "https://node-madaniyat.sanjarbek17.uz"


def test_supervisor_promotes_madaniyat_when_primary_offline(tmp_path, monkeypatch):
    _write_nodes(tmp_path, monkeypatch, {
        "satira": {"url": "http://satira.test"},
        "madaniyat": {"url": "http://madaniyat.test"},
    })
    monkeypatch.setenv("JARVIS_PRIMARY", "satira")
    monkeypatch.setattr(cluster, "node_urls", lambda: {"satira": "http://satira.test", "madaniyat": "http://madaniyat.test"})
    monkeypatch.setattr(cluster, "STATE", tmp_path / "state")
    monkeypatch.setattr(state_sync, "STATE", tmp_path / "state")
    monkeypatch.setattr(cluster, "LEASE_FILE", tmp_path / "state" / "cluster_lease.json")
    monkeypatch.setattr(cluster, "LOCAL_FILE", tmp_path / "state" / "cluster_local.json")
    (tmp_path / "state").mkdir()

    clock = {"t": 1000.0}
    running = {"madaniyat": False}
    lease = cluster.default_lease()
    lease["last_seen"]["satira"] = 800.0  # expired (> LEASE_TTL=120)
    cluster.save_lease(lease)

    ops = node_agent.ClusterOps(
        node_name="madaniyat",
        started_at=0.0,
        now=lambda: clock["t"],
        is_jarvis_running=lambda: running["madaniyat"],
        start_jarvis=lambda: running.update({"madaniyat": True}) or True,
        stop_jarvis=lambda: running.update({"madaniyat": False}),
        check_internet=AsyncMock(return_value=True),
        has_session=lambda: True,
        fetch_peer_status=AsyncMock(return_value=None),
    )
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "promoted"
    assert running["madaniyat"] is True


def test_failover_false_node_is_out_of_the_order_and_never_promotes(tmp_path, monkeypatch):
    """Ticket a71cbfbf: "failover": false keeps a server in the fleet but out of the tier order."""
    _write_nodes(tmp_path, monkeypatch, {
        "satira": {"url": "http://satira.test"},
        "madaniyat": {"url": "http://madaniyat.test", "failover": False},
        "milliy": {"url": "http://milliy.test"},
    })
    monkeypatch.setenv("JARVIS_PRIMARY", "satira")
    monkeypatch.delenv("JARVIS_CLUSTER_NODES", raising=False)
    assert cluster.tier_order() == ("satira", "milliy", "mac")
    assert "madaniyat" in config.remote_hosts()
    ops = node_agent.ClusterOps(
        node_name="madaniyat", started_at=0.0, now=lambda: 1000.0,
        is_jarvis_running=lambda: False, start_jarvis=lambda: True, stop_jarvis=lambda: None,
        check_internet=AsyncMock(return_value=True), has_session=lambda: True,
        fetch_peer_status=AsyncMock(return_value=None),
    )
    assert asyncio.run(node_agent.supervisor_tick(ops)) == "unknown-node"


def test_failover_json_puts_second_after_primary_and_skips(tmp_path, monkeypatch):
    """Ticket a71cbfbf: failover.json "second" goes right after the primary and "skip" drops a server."""
    _write_nodes(tmp_path, monkeypatch, {k: {"url": f"http://{k}.test"} for k in
                 ("satira", "madaniyat", "milliy", "gardtuz", "yoshlar", "operetta", "namangan", "andijon")})
    f = tmp_path / "failover.json"
    f.write_text('{"skip": ["madaniyat"], "second": "operetta"}')
    monkeypatch.setattr(cluster, "FAILOVER_FILE", f)
    monkeypatch.setenv("JARVIS_PRIMARY", "satira")
    monkeypatch.delenv("JARVIS_CLUSTER_NODES", raising=False)
    assert cluster.tier_order() == ("satira", "operetta", "milliy", "gardtuz", "yoshlar", "namangan", "andijon", "mac")
    f.write_text("not json")
    assert cluster.tier_order()[1] == "madaniyat"


def test_failover_json_second_applies_to_env_node_list(tmp_path, monkeypatch):
    """Ticket 93127c78: "second" also applies when JARVIS_CLUSTER_NODES sets the list; the env list is used as written."""
    f = tmp_path / "failover.json"
    f.write_text('{"skip": ["madaniyat"], "second": "operetta"}')
    monkeypatch.setattr(cluster, "FAILOVER_FILE", f)
    monkeypatch.setenv("JARVIS_PRIMARY", "satira")
    monkeypatch.setenv("JARVIS_CLUSTER_NODES", "satira,madaniyat,milliy,operetta")
    assert cluster.tier_order() == ("satira", "operetta", "madaniyat", "milliy", "mac")
