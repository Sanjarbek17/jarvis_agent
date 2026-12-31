"""A ticket only the Mac can do runs on the Mac, even in a project whose tickets build on a server (ticket 14b8850d:
the Jarvis App APK 0.42 release build went to andijon twice, where the Mac's signing key isn't, because only
projects had a host)."""
import asyncio
import json
import os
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


def test_ticket_host_falls_back_to_namangan_by_default(monkeypatch):
    monkeypatch.setitem(config.PROJECTS, "NoHost", {"folders": [], "local": True})
    monkeypatch.setattr(config, "reload_projects", lambda: None)
    monkeypatch.setattr(board, "project_host", config.project_host)
    t = board.Ticket(page_id="local:n1", ref="n1", project="NoHost", title="Task", status="", jarvis="", note="", sprint="", url="")
    assert board.ticket_host(t) == "namangan"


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


def test_server_worker_cannot_hand_off_non_mac_ticket_to_the_mac(boards, monkeypatch):
    t = localboard.add_ticket("Jarvis App", "build APK", "")
    r, _ = _server_runner(monkeypatch, mac_online=True)
    writes = []

    async def write(card, **kw):
        writes.append(kw)
        return True
    monkeypatch.setattr(r, "_write", write)
    assert not asyncio.run(r._handed_over(t, "andijon", "done here"))        # nothing changed: normal finish
    localboard.set_fields(t.ref, host="mac")                                  # bypassed CLI to set host=mac
    assert not asyncio.run(r._handed_over(t, "andijon", "ssh failed: tried to punt to Mac"))
    assert writes == []                                                       # never re-queued onto the Mac
    assert localboard.get(t.ref).host == ""                                   # cleared back to project default

    apk = localboard.add_ticket("Jarvis App", "sign APK", "", host="mac")     # explicitly created with on_mac
    assert not asyncio.run(r._handed_over(apk, "mac", "done"))                # it ran on the Mac: finishes normally


def test_board_cli_refuses_an_unknown_host(tmp_path):
    env = {**os.environ, "JARVIS_VAR": str(tmp_path), "JARVIS_NO_RELAY": "1"}
    out = subprocess.run([sys.executable, str(HERE / "scripts/board.py"), "edit", "nope1234", "--host", "windows"],
                         capture_output=True, text=True, env=env, cwd=HERE)
    assert out.returncode == 1 and "unknown host" in out.stderr


def test_board_cli_rejects_moving_non_mac_ticket_to_mac(tmp_path):
    base_env = {k: v for k, v in os.environ.items() if k != "JARVIS_OWNER"}
    # Hermetic: own projects file, not this machine's gitignored config/projects.json (it differs per node).
    projects = tmp_path / "projects.json"
    projects.write_text(json.dumps({
        "Gas Finder": {"host": "namangan", "local": True, "folders": []},
        "Jarvis": {"host": "namangan", "local": True, "folders": []},
        "Yo'lchi": {"host": "mac", "local": True, "folders": []}}))
    base_env.pop("JARVIS_DEFAULT_HOST", None)
    base_env.pop("JARVIS_PRIMARY", None)
    base_env["JARVIS_PROJECTS_FILE"] = str(projects)
    env = {**base_env, "JARVIS_VAR": str(tmp_path), "JARVIS_NO_RELAY": "1"}
    cli = [sys.executable, str(HERE / "scripts/board.py")]

    # Non-Mac project (Gas Finder runs on namangan), created without on_mac: edit --host mac is rejected
    added = subprocess.run([*cli, "add", "Gas Finder", "Fix satira SSH", "--queue"],
                           capture_output=True, text=True, env=env, cwd=HERE, check=True)
    ref = added.stdout.strip()
    bad = subprocess.run([*cli, "edit", ref, "--host", "mac"],
                         capture_output=True, text=True, env=env, cwd=HERE)
    assert bad.returncode == 1 and "not the Mac" in bad.stderr
    assert "Runs on:" not in subprocess.run([*cli, "show", ref],
                                            capture_output=True, text=True, env=env, cwd=HERE, check=True).stdout

    # Worker (JARVIS_OWNER set) cannot add a non-Mac project ticket with --host mac either
    worker_env = {**env, "JARVIS_OWNER": ref}
    bad_add = subprocess.run([*cli, "add", "Gas Finder", "Run on Mac instead", "--host", "mac"],
                             capture_output=True, text=True, env=worker_env, cwd=HERE)
    assert bad_add.returncode == 1 and "not the Mac" in bad_add.stderr

    # Explicit on_mac creation (without JARVIS_OWNER) succeeds, and editing that ticket with --host mac is allowed
    on_mac = subprocess.run([*cli, "add", "Gas Finder", "Explicit Mac task", "--host", "mac"],
                            capture_output=True, text=True, env=base_env | {"JARVIS_VAR": str(tmp_path), "JARVIS_NO_RELAY": "1"},
                            cwd=HERE, check=True)
    mac_ref = on_mac.stdout.strip()
    ok_edit = subprocess.run([*cli, "edit", mac_ref, "--title", "Explicit Mac task v2", "--host", "mac"],
                             capture_output=True, text=True, env=worker_env, cwd=HERE)
    assert ok_edit.returncode == 0
    assert "Runs on: the Mac" in subprocess.run([*cli, "show", mac_ref],
                                                capture_output=True, text=True, env=env, cwd=HERE, check=True).stdout

    # Mac project (Yo'lchi runs on mac) allows --host mac
    mac_proj = subprocess.run([*cli, "add", "Yo'lchi", "Mac project ticket"],
                              capture_output=True, text=True, env=env, cwd=HERE, check=True).stdout.strip()
    assert subprocess.run([*cli, "edit", mac_proj, "--host", "mac"],
                          capture_output=True, text=True, env=worker_env, cwd=HERE).returncode == 0

    # Jarvis runs on a server (not Mac), so a worker cannot redirect a Jarvis ticket to --host mac
    jarvis_ref = subprocess.run([*cli, "add", "Jarvis", "Server ticket"],
                                capture_output=True, text=True, env=env, cwd=HERE, check=True).stdout.strip()
    bad_jarvis = subprocess.run([*cli, "edit", jarvis_ref, "--host", "mac"],
                                capture_output=True, text=True, env=worker_env, cwd=HERE)
    assert bad_jarvis.returncode == 1 and "runs on namangan, not the Mac" in bad_jarvis.stderr


def test_worker_prompts_never_hand_off_server_tickets_to_mac(boards):
    t = localboard.add_ticket("Jarvis App", "Fix build", "")
    remote_note = runner._remote_worker_note(t, "andijon")
    assert "Never hand off this ticket" in remote_note
    assert f"board.py edit {t.ref} --host mac" not in remote_note
    prompt = runner._worker_prompt(t, HERE / "var" / "shots" / t.ref)
    assert "Never set `--host mac`" in prompt
    assert "Add `--host mac` to a ticket" not in prompt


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


def _t(project, title, host=""):
    return board.Ticket(page_id="local:r1", ref="r1", project=project, title=title, status="", jarvis="", note="",
                        sprint="", url="", host=host)


def test_restart_jarvis_ticket_goes_to_the_live_node(monkeypatch):
    """Ticket 7ea39955: "Restart Jarvis ..." filed with no host ran on namangan, not where the live Jarvis runs."""
    monkeypatch.setattr(board, "project_host", lambda p: "namangan")
    monkeypatch.setattr(board, "NODE_NAME", "satira")
    assert board.ticket_host(_t("Jarvis", "Restart Jarvis after the loop-hold fix")) == "satira"
    monkeypatch.setattr(board, "NODE_NAME", "andijon")          # the live role moved
    assert board.ticket_host(_t("Jarvis", "Restart Jarvis after the loop-hold fix")) == "andijon"


def test_other_tickets_and_pinned_restarts_route_as_before(monkeypatch):
    monkeypatch.setattr(board, "project_host", lambda p: "namangan")
    monkeypatch.setattr(board, "NODE_NAME", "satira")
    assert board.ticket_host(_t("Jarvis", "Fix the loop hold")) == "namangan"
    assert board.ticket_host(_t("Other", "Restart Jarvis")) == "namangan"
    assert board.ticket_host(_t("Jarvis", "Restart Jarvis", host="mac")) == "mac"


def test_a_ticket_titled_on_the_mac_is_pinned_whoever_files_it(boards):
    """Tickets 75fa1774 / 865537fa: "On the Mac, ..." tickets were stored unpinned and ran on namangan. The store
    itself now reads the machine from the title, so no filer has to remember to pass a host."""
    t = asyncio.run(board.add_ticket("Jarvis App", "On the Mac, scan var/logs for secrets", "", "test"))
    assert localboard.get(t.ref).host == "mac"
    other = asyncio.run(board.add_ticket("Jarvis App", "On the other hand, fix it", "", "test"))
    assert localboard.get(other.ref).host == ""
    own = asyncio.run(board.add_ticket("Jarvis App", "On the Mac, x", "", "test", host="andijon"))
    assert localboard.get(own.ref).host == "andijon"
