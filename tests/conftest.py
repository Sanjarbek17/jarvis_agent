"""Every test run gets its own temporary data folder, set before any Jarvis code is imported (ticket 6ced33f0):
Jarvis code reads it once (core/paths.py), so no test can write into the real data, whatever it forgets to patch."""
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock

os.environ["JARVIS_VAR"] = tempfile.mkdtemp(prefix="jarvis-test-var-")
os.environ.setdefault("HEAVY_LOCK", os.path.join(os.environ["JARVIS_VAR"], "heavy.lock"))
# ...and never hands a request to the real node running Jarvis (core/relay.py): with Jarvis on a server, scripts and
# tests on the Mac relay to it, so a test message or ticket would really reach Sanjar (ticket 14b8850d)
os.environ["JARVIS_NO_RELAY"] = "1"
# ...and git's global config is a temp file, so `git config --global safe.directory` (core/folderlinks._trust) never
# touches the real one (ticket b4d809c6)
_GITCONFIG = Path(os.environ["JARVIS_VAR"]) / "gitconfig"
_GITCONFIG.write_text("[user]\n\tname = Jarvis Test\n\temail = test@example.invalid\n")
os.environ["GIT_CONFIG_GLOBAL"] = str(_GITCONFIG)

import glob
import shutil

# node comes from nvm on satira, which the service's PATH lacks: tests that run web/app.js need it (ticket a7d01ee8)
if not shutil.which("node"):
    _nvm = sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin")))
    if _nvm:
        os.environ["PATH"] = _nvm[-1] + os.pathsep + os.environ.get("PATH", "")

import pytest

from tests import netguard

netguard.install()            # before any Jarvis code is imported (ticket 75d52384)

from core import board, flatmates, folderlinks, guard, hands, localboard, macremote, runner, usagewatch


_HOME = Path.home()
_REAL_LOGINS = [_HOME / ".gemini", _HOME / "snap" / "antigravity-cli", _HOME / ".claude", _HOME / ".claude.json"]


def _real_login_path(path) -> bool:
    """agy / Claude login files in the real home: no test may ever write them (ticket e282742a)."""
    p = Path(path).expanduser().absolute()
    return any(p == r or r in p.parents for r in _REAL_LOGINS)


@pytest.fixture(autouse=True)
def no_outside_addresses():
    """Any lookup of or connection to a real outside address fails the test (tests/netguard.py, ticket 75d52384)."""
    yield
    netguard.fail_if_reached()


@pytest.fixture(autouse=True)
def no_real_card_text(monkeypatch):
    """Notion and GitHub cards have no text in tests; cards of local boards are read for real (ticket 75d52384)."""
    real = board.body_lines

    async def body_lines(page_id):
        return await real(page_id) if localboard.is_local_page(page_id) or board._local_for_gh(page_id) else []

    monkeypatch.setattr(board, "body_lines", body_lines)


@pytest.fixture
def sign_in(monkeypatch):
    """sign_in("key") makes that bearer a logged-in session of the app server."""
    from core import appserver

    def add(key: str) -> None:
        real = appserver.load_sessions
        mine = {appserver._hash(key): {"device": "test", "created": time.time(), "used": time.time()}}
        monkeypatch.setattr(appserver, "load_sessions", lambda *a, **k: real(*a, **k) | mine)

    return add


@pytest.fixture
def no_supervisor(monkeypatch):
    """no_supervisor() stops the node agent's failover loop, which asks the real nodes. A call, because some tests need
    the real supervisor_tick first (ticket ddfd65a1)."""
    from scripts import node_agent

    def stub() -> None:
        monkeypatch.setattr(node_agent, "supervisor_tick", AsyncMock(return_value="off"))

    return stub


@pytest.fixture(autouse=True)
def no_real_claude_search(monkeypatch):
    """websearch's `claude -p` fallback would use the shared Claude login: blocked unless a test stubs it (ticket b971ba26)."""
    from core import websearch

    async def blocked(*a, **k):
        pytest.fail("test started a real `claude` web search: stub websearch._claude_search")  # not an Exception: search() would swallow it

    monkeypatch.setattr(websearch, "_claude_search", blocked)


@pytest.fixture(autouse=True)
def isolated_runner_state(tmp_path, monkeypatch):
    """Tests never see Jarvis's real state files (a real requeue list made the runner call Notion)."""
    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    # the machine's real folder links (satira has one) must not change what tests see (ticket b4d809c6)
    from core import folderlinks
    monkeypatch.setattr(folderlinks, "LINKS_FILE", tmp_path / "folder_links.json")
    # tests see no real processes: their made-up worker pids (123, 1234) are real ones here (ticket 1f6f9959)
    monkeypatch.setattr(hands.procs, "snapshot", dict)
    monkeypatch.setattr(runner, "REQUEUE_AFTER", tmp_path / "requeue_after.json")
    monkeypatch.setattr(runner, "RESTART_PENDING", tmp_path / "restart_pending")
    monkeypatch.setattr("core.workerscope.shutil", __import__("types").SimpleNamespace(which=lambda n: None))   # tests never wrap workers in a real systemd scope
    monkeypatch.setattr(runner, "HEARTBEAT", tmp_path / "runner_heartbeat")
    monkeypatch.setattr(runner, "PENDING", tmp_path / "pending_results.json")
    monkeypatch.setattr(runner, "REQUEUED", tmp_path / "requeued_after_restart.json")
    monkeypatch.setattr(runner, "RETRIED", tmp_path / "auto_retried.json")
    monkeypatch.setattr(runner, "ADDED", tmp_path / "added_to_tickets.json")
    monkeypatch.setattr(runner, "WRITE_TRIES", (0, 0, 0))
    monkeypatch.setattr(runner, "FROM_SANJAR", tmp_path / "from_sanjar.json")
    monkeypatch.setattr(runner, "USAGE_LIMIT", tmp_path / "usage_limit.json")
    monkeypatch.setattr(runner, "WORKERS", tmp_path / "workers.json")
    monkeypatch.setattr(runner, "FORGET", tmp_path / "forget_workers.json")
    monkeypatch.setattr(runner, "RUNNER_STATUS", tmp_path / "runner_status.json")
    monkeypatch.setattr(runner, "STALL_RECOVERIES", tmp_path / "stall_recoveries.json")
    monkeypatch.setattr(usagewatch, "FILE", tmp_path / "usage_watch.json")   # never the real usage state
    monkeypatch.setattr(usagewatch, "DAEMON_DIRS", [tmp_path / "daemon"])
    monkeypatch.setattr(flatmates, "APT_CONFIG", tmp_path / "apartment_config.json")   # never the live search's switch

    async def no_probe(*a, **kw):          # never a real Claude call from a test (ticket 59f4e775)
        return False
    monkeypatch.setattr(usagewatch, "probe", no_probe)
    monkeypatch.setattr(usagewatch, "fetch_claude_usage", lambda: None)   # never the real Claude account
    monkeypatch.setattr(usagewatch, "fetch_gemini_quota_cli", lambda: None)  # never shell out to real agy CLI
    monkeypatch.setattr(usagewatch, "_claude_live", {"data": None, "at": 0.0})

    async def _no_caffeinate(*cmd, stdin="", timeout=30):
        return 0, ""

    monkeypatch.setattr(macremote, "_run", _no_caffeinate)             # tests never wake the real display
    monkeypatch.setattr(macremote, "display_asleep", lambda: False)
    # a node's real folder links (satira has some) must not run in tests: they made real symlinks and `git config
    # --global` calls that tests faking subprocess.run then saw as their own (ticket a7d01ee8)
    monkeypatch.setattr(folderlinks, "LINKS_FILE", tmp_path / "no_folder_links.json")

    async def _no_chrome(owner, older_than=-1):
        pass

    monkeypatch.setattr(runner, "close_chrome_of", _no_chrome)      # never closes windows in the real Chrome
    monkeypatch.setattr(guard, "lock_screen", lambda: True)          # tests never lock the real Mac...


    async def _no_camera():
        return None, "camera blocked in tests"

    monkeypatch.setattr(guard, "take_photo", _no_camera)             # ...or turn the real camera on (ticket 04cf4647)
    monkeypatch.setattr(guard, "AUTOMATION", tmp_path / "automation_input")   # never the real marker
    monkeypatch.setattr(guard, "CAMERA", ["-f", "lavfi", "-i", "testsrc=size=320x240:rate=30"])   # even a direct call
    monkeypatch.setattr(runner, "online", lambda timeout=3: True)
    monkeypatch.setattr(runner, "project_host", lambda p: runner.NODE_NAME)
    monkeypatch.setattr(board, "project_host", lambda p: runner.NODE_NAME)   # board.ticket_host() asks it
    from core import accounts, aptclient, config, macjobs, maclink, origin, remote
    monkeypatch.setattr(config, "NODES_FILE", tmp_path / "nodes.json")
    monkeypatch.setattr(config, "NODES", {})
    monkeypatch.setattr(config, "_nodes", {"mtime": 0.0})
    monkeypatch.delenv("JARVIS_CLUSTER_NODES", raising=False)
    monkeypatch.delenv("JARVIS_DEFAULT_HOST", raising=False)
    monkeypatch.setattr(maclink, "LOCAL_AGENT", "")                     # tests never reach the real node agent / Mac
    monkeypatch.setattr(maclink, "_status", {"at": 0.0, "online": False})
    monkeypatch.setattr(remote, "_node_status", {})
    monkeypatch.delenv("JARVIS_CLUSTER_TOKEN", raising=False)
    monkeypatch.setattr(aptclient, "STATE_FILE", tmp_path / "apartment_client.json")
    monkeypatch.setattr(aptclient, "APT_CONFIG", tmp_path / "apartment_config.json")
    monkeypatch.setattr(aptclient, "APT_VIEW", tmp_path / "group_view.json")
    monkeypatch.setattr(aptclient, "ORDERS_DIR", tmp_path / "apartment_orders")
    # Never the real config/projects.json: whether Apartment Search is "stopped" there must not change tests.
    monkeypatch.setattr(aptclient, "PROJECTS_FILE", tmp_path / "no_projects.json")
    from core import outbox, upwork_bot
    monkeypatch.setattr(outbox, "PROJECTS_FILE", tmp_path / "no_projects.json")
    # a long notice in one test made the outbox take the next test's text for the rest of it (ticket 75d52384)
    monkeypatch.setattr(upwork_bot, "_more_until", 0.0)
    monkeypatch.setattr(aptclient, "DEBOUNCE_SECONDS", 0)
    monkeypatch.setattr(aptclient, "_pending", [])
    monkeypatch.setattr(aptclient, "_running", False)
    monkeypatch.setattr(aptclient, "_view_cache", {"at": 0.0, "rows": None})
    monkeypatch.setattr(macjobs, "LAUNCH_AGENTS_DIR", tmp_path / "LaunchAgents")
    monkeypatch.setattr(origin, "FILE", tmp_path / "ticket_origin.json")
    monkeypatch.setattr(accounts, "ACCOUNTS_FILE", tmp_path / "agy_accounts.json")
    monkeypatch.setattr(accounts, "APPLIED_FILE", tmp_path / "agy_applied.json")
    monkeypatch.setattr(accounts, "LINUX_TOKEN_PATHS", [tmp_path / "antigravity-oauth-token"])
    # Never the real snap agy login either: a test writing it logged satira's agy out (ticket e282742a).
    monkeypatch.setattr(accounts, "snap_token_paths", lambda: [tmp_path / "snap-agy" / "antigravity-oauth-token"])
    # ...and if a future test still reaches a real login file, it fails instead of logging a node out.
    real_write = accounts._write_json_0600

    def _guarded_write(path, data):
        assert not _real_login_path(path), f"test tried to overwrite a real login file: {path}"
        return real_write(path, data)

    monkeypatch.setattr(accounts, "_write_json_0600", _guarded_write)
    # Never the real agy binary from brain.py: an unstubbed ensure_agy_mcp ran `agy mcp add jarvis` and put a throwaway
    # key in ~/.gemini/config/mcp_config.json, cutting the live brain off from its tools (ticket 80c77866). A missing
    # binary makes subprocess raise OSError, which ensure_agy_mcp already handles (tests that fake subprocess.run still work).
    from core import brain
    monkeypatch.setattr(brain, "AGY_CLI", str(tmp_path / "no-agy-in-tests"))
    monkeypatch.setattr(accounts, "read_os_credential", lambda: None)
    monkeypatch.setattr(accounts, "write_os_credential", lambda payload: True)

    async def _no_acct_probe(*a, **kw):
        return None

    monkeypatch.setattr(accounts, "probe_current_quota", _no_acct_probe)

