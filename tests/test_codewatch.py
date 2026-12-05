"""The Mac's standby Jarvis reloads when new code lands in dev (ticket 20700c09): it kept serving Mac-link jobs with
the code it loaded at start, so a job merged later (`windows`) was "unknown (older code there?)" until a restart."""
import asyncio
import subprocess
from pathlib import Path

from core import codewatch, maclink


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "jarvis"
    (repo / "core").mkdir(parents=True)
    _git(tmp_path, "init", "-q", "-b", "dev", str(repo))
    _git(repo, "config", "user.email", "t@t"), _git(repo, "config", "user.name", "t")
    (repo / "jarvis.py").write_text("x = 1\n")
    (repo / "core" / "macjobs.py").write_text("jobs = []\n")
    _git(repo, "add", "-A"), _git(repo, "commit", "-qm", "start")
    return repo


def _commit(repo: Path, path: str, text: str) -> None:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)
    _git(repo, "add", "-A"), _git(repo, "commit", "-qm", f"change {path}")


def test_a_new_dev_commit_with_runtime_code_needs_a_reload(tmp_path):
    repo = _repo(tmp_path)
    loaded = codewatch.head(repo)
    assert loaded[1] == "dev" and codewatch.new_code(repo, loaded) == []
    _commit(repo, "core/macjobs.py", "jobs = ['windows']\n")
    assert codewatch.new_code(repo, loaded) == ["core/macjobs.py"]


def test_changes_the_running_process_never_imported_dont_restart_it(tmp_path):
    repo = _repo(tmp_path)
    loaded = codewatch.head(repo)
    _commit(repo, "scripts/board.py", "print(1)\n")       # scripts run fresh each time
    _commit(repo, "tests/test_x.py", "pass\n")
    _commit(repo, "core/notes.md", "doc\n")
    assert codewatch.new_code(repo, loaded) == []


def test_a_worker_branch_checked_out_in_the_main_checkout_is_not_loaded(tmp_path):
    repo = _repo(tmp_path)
    loaded = codewatch.head(repo)
    _git(repo, "checkout", "-qb", "ticket-1")
    _commit(repo, "core/macjobs.py", "half done\n")
    assert codewatch.new_code(repo, loaded) == []          # waits until the checkout is back on dev
    _git(repo, "checkout", "-q", "dev")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "ticket-1")
    assert codewatch.new_code(repo, loaded) == ["core/macjobs.py"]


def test_a_half_done_merge_is_not_loaded(tmp_path):
    repo = _repo(tmp_path)
    loaded = codewatch.head(repo)
    _commit(repo, "core/macjobs.py", "new\n")
    gitdir = Path(_git(repo, "rev-parse", "--absolute-git-dir"))
    (gitdir / "MERGE_HEAD").write_text(_git(repo, "rev-parse", "HEAD") + "\n")
    assert codewatch.new_code(repo, loaded) == []
    (gitdir / "MERGE_HEAD").unlink()
    assert codewatch.new_code(repo, loaded) == ["core/macjobs.py"]


def test_the_standby_restarts_only_once_it_is_idle(tmp_path):
    repo = _repo(tmp_path)
    loaded = codewatch.head(repo)
    state = {"busy": True, "checks": 0, "stopped": 0}

    def busy():
        state["checks"] += 1
        if state["checks"] >= 3:
            state["busy"] = False                      # the Mac task finished
        return state["busy"]

    async def go():
        watcher = asyncio.create_task(codewatch.reload_when_new_code(
            busy, repo, loaded, every=0.01, idle_every=0.01, stop=lambda: state.__setitem__("stopped", state["stopped"] + 1)))
        await asyncio.sleep(0.1)
        assert state["stopped"] == 0 and state["checks"] == 0   # same code: never even asks whether it's busy
        _commit(repo, "jarvis.py", "x = 2\n")
        await asyncio.wait_for(watcher, 10)

    asyncio.run(go())
    assert state["stopped"] == 1 and state["checks"] >= 3 and not state["busy"]


def test_link_jobs_in_flight_are_counted():
    async def go():
        seen = {}
        started, release = asyncio.Event(), asyncio.Event()

        async def slow(a):
            started.set()
            await release.wait()
            return {}

        class Client:                                   # stands in for one server's node agent
            polls = 0

            async def get(self, url, **kw):
                Client.polls += 1
                if Client.polls > 1:
                    await asyncio.sleep(3600)
                return type("R", (), {"raise_for_status": lambda s: None,
                                      "json": lambda s: {"jobs": [{"id": "1", "op": "windows"}]}})()

            async def post(self, url, **kw):
                return type("R", (), {"raise_for_status": lambda s: None})()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        import httpx
        real = httpx.AsyncClient
        httpx.AsyncClient = lambda *a, **kw: Client()
        try:
            serving = asyncio.create_task(maclink._serve_one("namangan", "http://x", {"windows": slow}))
            await asyncio.wait_for(started.wait(), 5)
            seen["during"] = maclink.jobs_in_flight()
            release.set()
            for _ in range(100):
                if not maclink.jobs_in_flight():
                    break
                await asyncio.sleep(0.01)
            seen["after"] = maclink.jobs_in_flight()
            serving.cancel()
        finally:
            httpx.AsyncClient = real
        return seen

    assert asyncio.run(go()) == {"during": 1, "after": 0}


def test_a_pending_reload_looks_for_idle_every_few_seconds(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    loaded = codewatch.head(repo)
    _commit(repo, "core/macjobs.py", "new\n")
    waits, state = [], {"busy": 3, "stopped": False}

    async def fake_sleep(s):
        waits.append(s)

    def busy():
        state["busy"] -= 1
        return state["busy"] >= 0

    monkeypatch.setattr(codewatch.asyncio, "sleep", fake_sleep)
    asyncio.run(codewatch.reload_when_new_code(busy, repo, loaded, every=60, idle_every=2,
                                               stop=lambda: state.__setitem__("stopped", True)))
    assert state["stopped"] and waits == [60, 2, 2, 2]   # one normal look, then quick ones until it's idle


# --- the standby follows origin/dev while a server is primary (ticket d84d61dd) ---------------------------------------
# Namangan pushes its finished tickets to GitHub's dev and syncs only the servers, so the Mac's checkout stayed behind
# (691e63e1 reached origin/dev at 12:40, the Mac's standby at 13:47 when someone pulled by hand).

def _origin_and_mac(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """A bare 'GitHub', the Mac's checkout cloned from it on dev, and a server's clone that pushes to it."""
    from core import gitsync
    work = _repo(tmp_path)
    origin = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(origin))
    mac, server = tmp_path / "mac", tmp_path / "server"
    for d in (mac, server):
        _git(tmp_path, "clone", "-q", "-b", "dev", str(origin), str(d))
        _git(d, "config", "user.email", "t@t"), _git(d, "config", "user.name", "t")
    monkeypatch.setattr(gitsync, "github_remote_url", lambda repo: "https://github.com/Sanjarbek17/jarvis.git")
    return mac, server


def _server_merges(server: Path, path: str, text: str) -> str:
    _commit(server, path, text)
    _git(server, "push", "-q", "origin", "dev")
    return _git(server, "rev-parse", "HEAD")


def test_the_mac_checkout_fast_forwards_to_what_the_primary_pushed(tmp_path, monkeypatch):
    mac, server = _origin_and_mac(tmp_path, monkeypatch)
    loaded = codewatch.head(mac)
    (mac / "jarvis.db").write_text("stray untracked file\n")      # the real checkout has these: they mustn't block it
    new = _server_merges(server, "core/serverdocs.py", "docs = 1\n")
    assert codewatch.follow_origin(mac) == "pulled"
    assert codewatch.head(mac) == (new, "dev")
    assert codewatch.new_code(mac, loaded) == ["core/serverdocs.py"]
    assert codewatch.follow_origin(mac) == "up_to_date"


def test_a_worker_using_the_mac_checkout_is_left_alone(tmp_path, monkeypatch):
    mac, server = _origin_and_mac(tmp_path, monkeypatch)
    before = codewatch.head(mac)[0]
    _server_merges(server, "core/serverdocs.py", "docs = 1\n")

    (mac / "jarvis.py").write_text("x = 'being edited'\n")        # uncommitted work on dev
    assert codewatch.follow_origin(mac) == "dirty_skipped"
    assert codewatch.head(mac)[0] == before and "being edited" in (mac / "jarvis.py").read_text()
    _git(mac, "checkout", "-q", "--", "jarvis.py")

    gitdir = Path(_git(mac, "rev-parse", "--absolute-git-dir"))
    (gitdir / "MERGE_HEAD").write_text(before + "\n")              # a worker's merge half done
    assert codewatch.follow_origin(mac) == "git_busy"
    (gitdir / "MERGE_HEAD").unlink()

    _git(mac, "checkout", "-qb", "ticket-1")                       # a worker's own branch
    assert codewatch.follow_origin(mac) == "not_on_dev"
    assert _git(mac, "rev-parse", "dev") == before
    _git(mac, "checkout", "-q", "dev")


def test_a_diverged_dev_is_never_forced(tmp_path, monkeypatch):
    mac, server = _origin_and_mac(tmp_path, monkeypatch)
    _server_merges(server, "core/a.py", "a = 1\n")
    _commit(mac, "core/b.py", "b = 1\n")                          # merged on the Mac, not pushed yet
    mine = codewatch.head(mac)[0]
    assert codewatch.follow_origin(mac) == "diverged"
    assert codewatch.head(mac)[0] == mine


def test_the_standby_reloads_with_code_only_the_primary_merged(tmp_path, monkeypatch):
    mac, server = _origin_and_mac(tmp_path, monkeypatch)
    loaded = codewatch.head(mac)
    stopped = []

    async def go():
        watcher = asyncio.create_task(codewatch.reload_when_new_code(
            lambda: False, mac, loaded, every=0.01, idle_every=0.01, stop=lambda: stopped.append(1)))
        await asyncio.sleep(0.2)
        assert not stopped
        await asyncio.to_thread(_server_merges, server, "core/macjobs.py", "jobs = ['docs']\n")
        await asyncio.wait_for(watcher, 20)

    asyncio.run(go())
    assert stopped == [1] and "docs" in (mac / "core" / "macjobs.py").read_text()
