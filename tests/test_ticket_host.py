"""A ticket only the Mac can do runs on the Mac, even in a project whose tickets build on a server (ticket 14b8850d:
the Jarvis App APK 0.42 release build went to andijon twice, where the Mac's signing key isn't, because only
projects had a host)."""
import asyncio
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from core import board, config, localboard, maclink, relay, runner

HERE = Path(__file__).parent.parent


@pytest.fixture
def boards(monkeypatch, tmp_path):
    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    monkeypatch.setattr(localboard, "_ready", set())
    monkeypatch.setitem(config.PROJECTS, "Jarvis App", {"folders": [], "local": True, "host": "andijon"})
    monkeypatch.setattr(config, "reload_projects", lambda: None)
    monkeypatch.setattr(board, "project_host", config.project_host)     # the real lookup, not conftest's stand-in


def test_ticket_host_wins_over_the_project_host(boards):
    plain = localboard.add_ticket("Jarvis App", "window switcher", "")
    apk = localboard.add_ticket("Jarvis App", "build and publish APK 0.42", "", host="mac")
    assert board.ticket_host(localboard.get(plain.ref)) == "andijon"
    assert board.pinned_to(localboard.get(plain.ref)) == ""
    assert board.ticket_host(localboard.get(apk.ref)) == "mac"
    assert "runs on the Mac" in localboard.get(apk.ref).line()
    localboard.set_fields(apk.ref, host="")
    assert board.ticket_host(localboard.get(apk.ref)) == "andijon"


def test_clean_host():
    assert board.clean_host(" Mac ") == "mac"
    assert board.clean_host("") == ""
    with pytest.raises(ValueError):
        board.clean_host("windows")


def test_old_board_gets_the_host_column(monkeypatch, tmp_path):
    db = tmp_path / "boards.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE tickets (ref TEXT PRIMARY KEY, project TEXT NOT NULL, title TEXT NOT NULL, "
                "body TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT '', jarvis TEXT NOT NULL DEFAULT '', "
                "note TEXT NOT NULL DEFAULT '', sprint TEXT NOT NULL DEFAULT '', due TEXT NOT NULL DEFAULT '', "
                "notion_url TEXT NOT NULL DEFAULT '', created TEXT NOT NULL, edited TEXT NOT NULL, "
                "start_after TEXT NOT NULL DEFAULT '', after TEXT NOT NULL DEFAULT '')")
    con.execute("INSERT INTO tickets (ref, project, title, created, edited) VALUES ('old1', 'P', 'old', 'x', 'x')")
    con.commit()
    con.close()
    monkeypatch.setattr(localboard, "DB", db)
    monkeypatch.setattr(localboard, "_ready", set())
    assert localboard.get("old1").host == ""
    localboard.set_fields("old1", host="mac")
    assert localboard.get("old1").host == "mac"


def _server_runner(monkeypatch, mac_online: bool):
    """A runner on the namangan server (it runs Jarvis); andijon tickets are remote, the Mac is linked or not."""
    monkeypatch.setattr(runner, "IS_MAC", False)
    monkeypatch.setattr(runner, "NODE_NAME", "namangan")

    async def available(fresh=False):
        return mac_online
    monkeypatch.setattr(maclink, "available", available)
    monkeypatch.setattr(runner, "limited_until", lambda: 0.0)
    monkeypatch.setattr(runner.usagewatch, "report_reset", lambda: asyncio.sleep(0))
    monkeypatch.setattr(runner, "online", lambda: True)
    monkeypatch.setattr(runner.accounts, "configured_engine", lambda e: "claude")
    monkeypatch.setattr(runner, "projects_version", lambda: 0)
    r = runner.Runner(lambda *a: None)
    r._projects_ver = 0
    launched = []
    monkeypatch.setattr(r, "_launch", lambda t, adopt=None: launched.append(t.ref))
    return r, launched


def test_mac_ticket_waits_for_the_mac_and_never_runs_elsewhere(boards, monkeypatch):
    apk = localboard.add_ticket("Jarvis App", "build APK", "", host="mac")

    async def queued():
        return [localboard.get(apk.ref)]
    monkeypatch.setattr(board, "queued", queued)
    r, launched = _server_runner(monkeypatch, mac_online=False)
    asyncio.run(r._tick())
    assert launched == []
    assert "the Mac" in r.wait_reason

    r, launched = _server_runner(monkeypatch, mac_online=True)
    asyncio.run(r._tick())
    assert launched == [apk.ref]


def test_work_on_a_mac_ticket_does_not_fall_back_to_the_server(boards, monkeypatch):
    apk = localboard.add_ticket("Jarvis App", "build APK", "", host="mac")
    r, _ = _server_runner(monkeypatch, mac_online=False)
    writes = []

    async def write(card, **kw):
        writes.append(kw)
        return True
    monkeypatch.setattr(r, "_write", write)
    asyncio.run(r._work(localboard.get(apk.ref)))
    assert writes == []                       # never marked Working on namangan
    assert apk.ref in r.finished and apk.ref not in r.hosts


def test_server_worker_sends_its_ticket_to_the_mac(boards, monkeypatch):
    t = localboard.add_ticket("Jarvis App", "build APK", "")
    r, _ = _server_runner(monkeypatch, mac_online=True)
    writes = []

    async def write(card, **kw):
        writes.append(kw)
        return True
    monkeypatch.setattr(r, "_write", write)
    assert not asyncio.run(r._handed_over(t, "andijon", "done here"))        # nothing changed: normal finish
    localboard.set_fields(t.ref, host="mac")                                  # the worker ran board.py edit --host mac
    assert asyncio.run(r._handed_over(t, "andijon", "built nothing: needs the Mac's key"))
    assert writes[-1]["jarvis"] == "Queued" and "the Mac" in writes[-1]["note"]
    assert not asyncio.run(r._handed_over(t, "mac", "done"))                  # it ran on the Mac: finishes normally


def test_board_cli_refuses_an_unknown_host(tmp_path):
    import os
    env = {**os.environ, "JARVIS_VAR": str(tmp_path), "JARVIS_NO_RELAY": "1"}
    out = subprocess.run([sys.executable, str(HERE / "scripts/board.py"), "edit", "nope1234", "--host", "windows"],
                         capture_output=True, text=True, env=env, cwd=HERE)
    assert out.returncode == 1 and "unknown host" in out.stderr


def test_relay_sends_a_user_agent_cloudflare_accepts(monkeypatch):
    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    def urlopen(req, timeout):
        seen["ua"] = req.get_header("User-agent")
        return Resp()
    monkeypatch.setattr(relay.urllib.request, "urlopen", urlopen)
    relay._request("https://node.example/cluster/status", "t")
    assert seen["ua"] and not seen["ua"].startswith("Python-urllib")
