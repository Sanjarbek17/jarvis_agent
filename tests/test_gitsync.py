"""Tests for core.gitsync: private GitHub repo creation, .gitignore guards, dev sync, and secret SSH sync."""
import asyncio
import io
import json
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import gitsync


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _init_committed_repo(path: Path, files: dict[str, str] | None = None, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", branch)
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.com")
    for rel, content in (files or {"README.md": "hello\n"}).items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")


def test_ensure_gitignore_preserves_existing_and_places_negations_after_glob(tmp_path):
    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / ".gitignore").write_text("!.env.example\nbuild/\n.env.*\n")

    assert gitsync.ensure_gitignore(repo) is True
    text = (repo / ".gitignore").read_text()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    assert ".env" in lines
    assert "key.properties" in lines
    assert "*.pem" in lines
    # !.env.example appeared before .env.*, so ensure_gitignore appends it after .env.*
    last_glob = max(i for i, ln in enumerate(lines) if ln == ".env.*")
    last_example = max(i for i, ln in enumerate(lines) if ln == "!.env.example")
    assert last_example > last_glob
    # Second call is idempotent
    assert gitsync.ensure_gitignore(repo) is False


def test_untrack_secret_files_keeps_disk_files_and_templates(tmp_path):
    repo = tmp_path / "proj"
    _init_committed_repo(
        repo,
        {
            ".env": "SECRET=123\n",
            ".env.production": "SECRET=456\n",
            ".env.example": "SECRET=\n",
            "credentials.json": "{}\n",
            "app.py": "print('ok')\n",
        },
    )

    removed = gitsync.untrack_secret_files(repo)
    assert set(removed) == {".env", ".env.production", "credentials.json"}
    # Files remain on disk
    assert (repo / ".env").exists()
    assert (repo / "credentials.json").exists()
    # Templates and normal files stay tracked
    tracked = set(_git(repo, "ls-files").stdout.splitlines())
    assert ".env.example" in tracked
    assert "app.py" in tracked
    assert ".env" not in tracked


def test_scan_tracked_secrets_flags_tokens_and_ignores_templates(tmp_path):
    repo = tmp_path / "proj"
    tok = "ghp_" + "A" * 24
    _init_committed_repo(
        repo,
        {
            ".env.example": f"TOKEN={tok}\n",
            "config.py": f'API = "{tok}"\n',
        },
    )
    hits = gitsync.scan_tracked_secrets(repo)
    assert len(hits) == 1
    assert hits[0][0] == "config.py"


def test_ensure_git_repo_initializes_non_git_and_preserves_dirty_files(tmp_path):
    # Case 1: non-git folder
    plain = tmp_path / "plain_app"
    plain.mkdir()
    (plain / "main.py").write_text("print(1)\n")
    (plain / ".env").write_text("TOKEN=secret\n")

    root, notes = gitsync.ensure_git_repo(plain)
    assert root == plain.resolve()
    assert "initialized git repo" in notes
    branches = set(_git(root, "branch", "--format=%(refname:short)").stdout.splitlines())
    assert {"main", "dev"} <= branches
    tracked = set(_git(root, "ls-files").stdout.splitlines())
    assert "main.py" in tracked
    assert ".gitignore" in tracked
    assert ".env" not in tracked

    # Case 2: existing git repo with dirty unrelated file only commits .gitignore
    existing = tmp_path / "existing_app"
    _init_committed_repo(existing, {"app.py": "v1\n"})
    (existing / "app.py").write_text("v2 dirty\n")
    root2, _ = gitsync.ensure_git_repo(existing)
    assert root2 == existing.resolve()
    status = _git(root2, "status", "--porcelain").stdout.strip()
    assert status == "M app.py"


def test_infer_github_owner_uses_config_sibling_or_default(tmp_path, monkeypatch):
    dev = tmp_path / "dev"
    monkeypatch.setattr(gitsync, "DEV", dev)
    sib = dev / "backend" / "svc"
    _init_committed_repo(sib)
    _git(sib, "remote", "add", "origin", "https://github.com/bhgroupai/svc.git")

    app = dev / "frontend" / "web"
    app.mkdir(parents=True)
    projects = {
        "Explicit": {"github_owner": "custom-org", "folders": ["frontend/web"]},
        "Sibling": {"folders": ["backend/svc", "frontend/web"]},
        "Personal": {"folders": ["frontend/web"]},
    }
    assert gitsync.infer_github_owner("Explicit", app, projects) == "custom-org"
    assert gitsync.infer_github_owner("Sibling", app, projects) == "bhgroupai"
    assert gitsync.infer_github_owner("Personal", app, projects) == "Sanjarbek17"


def test_ensure_private_github_repo_creates_and_pushes_main_and_dev(tmp_path, monkeypatch):
    dev = tmp_path / "dev"
    monkeypatch.setattr(gitsync, "DEV", dev)
    proj = dev / "side_project" / "my_tool"
    _init_committed_repo(proj, {"app.py": "print('hi')\n", ".env": "KEY=val\n"})

    bare = tmp_path / "remotes" / "Sanjarbek17" / "my_tool.git"
    bare.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)

    gh_calls: list[tuple[str, ...]] = []

    def fake_gh(*args: str, cwd=None, timeout=60):
        gh_calls.append(args)
        if args[:2] == ("repo", "view"):
            return SimpleNamespace(returncode=1, stdout="", stderr="not found")
        if args[:2] == ("repo", "create"):
            return SimpleNamespace(returncode=0, stdout="https://github.com/Sanjarbek17/my_tool\n", stderr="")
        raise AssertionError(f"unexpected gh call: {args}")

    # Rewrite https://github.com/ -> local bare repos via git -c / GIT_CONFIG
    real_git = gitsync._git

    def fake_git(repo: Path, *args: str, timeout: int = 120, use_auth: bool = False):
        mapped = [str(bare) if a == "https://github.com/Sanjarbek17/my_tool.git" else a for a in args]
        return real_git(repo, *mapped, timeout=timeout, use_auth=False)

    monkeypatch.setattr(gitsync, "_gh", fake_gh)
    monkeypatch.setattr(gitsync, "_git", fake_git)

    res = gitsync.ensure_private_github_repo(proj, project="My Tool", projects={"My Tool": {"folders": ["side_project/my_tool"]}})
    assert res["ok"] is True
    assert res["action"] == "created"
    assert res["slug"] == "Sanjarbek17/my_tool"
    assert set(res["pushed"]) == {"main", "dev"}
    assert ("repo", "create", "Sanjarbek17/my_tool", "--private") in gh_calls

    remote_branches = set(
        subprocess.run(["git", "-C", str(bare), "branch", "--format=%(refname:short)"], capture_output=True, text=True)
        .stdout.splitlines()
    )
    assert {"main", "dev"} <= remote_branches


def test_ensure_private_github_repo_skips_non_github_remotes_and_blocks_secrets(tmp_path, monkeypatch):
    # Non-GitHub remote (like effortless_english) is preserved untouched
    r1 = tmp_path / "effortless"
    _init_committed_repo(r1)
    _git(r1, "remote", "add", "school", "school:effortless.git")
    res1 = gitsync.ensure_private_github_repo(r1, project="Effortless", projects={})
    assert res1["action"] == "skipped_non_github_remote"

    # Hardcoded secret blocks repo creation and push
    r2 = tmp_path / "leaky"
    _init_committed_repo(r2, {"leak.py": 'TOKEN = "ghp_' + "Z" * 24 + '"\n'})
    monkeypatch.setattr(gitsync, "_gh", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not call gh")))
    res2 = gitsync.ensure_private_github_repo(r2, project="Leaky", projects={})
    assert res2["ok"] is False
    assert res2["action"] == "blocked_secrets"
    assert res2["secrets"][0][0] == "leak.py"


def test_ensure_private_github_repo_handles_diverged_name_collision(tmp_path, monkeypatch):
    proj = tmp_path / "game"
    _init_committed_repo(proj, {"game.py": "new game\n"})

    colliding_bare = tmp_path / "remotes" / "game.git"
    other = tmp_path / "other"
    _init_committed_repo(other, {"old.txt": "unrelated\n"})
    subprocess.run(["git", "init", "--bare", str(colliding_bare)], check=True, capture_output=True)
    _git(other, "remote", "add", "origin", str(colliding_bare))
    _git(other, "push", "origin", "main")

    fallback_bare = tmp_path / "remotes" / "arcade-game.git"
    subprocess.run(["git", "init", "--bare", str(fallback_bare)], check=True, capture_output=True)

    created_slugs: list[str] = []

    def fake_gh(*args: str, cwd=None, timeout=60):
        if args[:2] == ("repo", "view"):
            if args[2] == "Sanjarbek17/game":
                return SimpleNamespace(returncode=0, stdout='{"name":"game","isPrivate":true}', stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="not found")
        if args[:2] == ("repo", "create"):
            created_slugs.append(args[2])
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(args)

    real_git = gitsync._git

    def fake_git(repo: Path, *args: str, timeout: int = 120, use_auth: bool = False):
        repl = {
            "https://github.com/Sanjarbek17/game.git": str(colliding_bare),
            "https://github.com/Sanjarbek17/arcade-game.git": str(fallback_bare),
        }
        mapped = [repl.get(a, a) for a in args]
        return real_git(repo, *mapped, timeout=timeout, use_auth=False)

    monkeypatch.setattr(gitsync, "_gh", fake_gh)
    monkeypatch.setattr(gitsync, "_git", fake_git)

    res = gitsync.ensure_private_github_repo(proj, project="Arcade", projects={})
    assert res["ok"] is True
    assert res["slug"] == "Sanjarbek17/arcade-game"
    assert created_slugs == ["Sanjarbek17/arcade-game"]


def test_sync_dev_local_pushes_ahead_and_pulls_behind(tmp_path):
    bare = tmp_path / "github.com" / "Sanjarbek17" / "origin.git"
    bare.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)

    a = tmp_path / "clone_a"
    _init_committed_repo(a, {"f.txt": "1\n"})
    _git(a, "branch", "dev", "main")
    _git(a, "checkout", "dev")
    _git(a, "remote", "add", "origin", str(bare))
    _git(a, "push", "-u", "origin", "main")
    _git(a, "push", "-u", "origin", "dev")

    b = tmp_path / "clone_b"
    subprocess.run(["git", "clone", "-b", "dev", str(bare), str(b)], check=True, capture_output=True)
    _git(b, "config", "user.name", "Test")
    _git(b, "config", "user.email", "test@example.com")

    # A commits ahead -> sync_dev_local pushes
    (a / "f.txt").write_text("2\n")
    _git(a, "add", "f.txt")
    _git(a, "commit", "-m", "from a")
    assert gitsync.sync_dev_local(a)["status"] == "pushed"

    # B pulls behind
    assert gitsync.sync_dev_local(b)["status"] == "pulled"
    assert (b / "f.txt").read_text() == "2\n"


def test_discover_and_pack_secrets_excludes_jarvis_env_and_templates(tmp_path, monkeypatch):
    here = tmp_path / "dev" / "jarvis"
    here.mkdir(parents=True)
    (here / ".env").write_text("JARVIS_NODE_NAME=mac\n")
    monkeypatch.setattr(gitsync, "HERE", here)
    assert gitsync.discover_secret_files(here) == []

    proj = tmp_path / "dev" / "app"
    (proj / "backend").mkdir(parents=True)
    (proj / ".env").write_text("A=1\n")
    (proj / ".env.example").write_text("A=\n")
    (proj / "backend" / ".env").write_text("B=2\n")
    (proj / "keys").mkdir()
    (proj / "keys" / "rel.jks").write_bytes(b"JKS")
    (proj / ".venv").mkdir()
    (proj / ".venv" / ".env").write_text("IGNORE=1\n")

    found = gitsync.discover_secret_files(proj)
    assert [p.as_posix() for p in found] == [".env", "backend/.env", "keys/rel.jks"]

    blob = gitsync.pack_secrets_tar(proj, found)
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        names = tar.getnames()
        modes = {m.name: m.mode for m in tar.getmembers()}
    assert names == [".env", "backend/.env", "keys/rel.jks"]
    assert all(m == 0o600 for m in modes.values())


def test_sync_folder_runs_ssh_git_and_secret_sync(tmp_path, monkeypatch):
    dev = tmp_path / "dev"
    monkeypatch.setattr(gitsync, "DEV", dev)
    monkeypatch.setattr(gitsync, "HERE", tmp_path / "other_here")
    proj = dev / "side_project" / "demo"
    _init_committed_repo(proj, {"app.py": "ok\n"})
    _git(proj, "branch", "dev", "main")
    _git(proj, "remote", "add", "origin", "https://github.com/Sanjarbek17/demo.git")
    (proj / ".env").write_text("SECRET=xyz\n")

    monkeypatch.setattr(gitsync, "sync_dev_local", lambda repo: {"status": "up_to_date"})

    ssh_calls: list[tuple] = []

    def fake_ssh(host, script, args=None, *, input_bytes=None, timeout=180):
        ssh_calls.append((host, args, input_bytes is not None))
        return SimpleNamespace(returncode=0, stdout=b"OK dev abc1234\n", stderr=b"")

    monkeypatch.setattr(gitsync, "_ssh_run", fake_ssh)
    res = gitsync.sync_folder(proj, project="Demo", hosts=("andijon", "namangan"))

    assert res["ok"] is True
    assert res["secret_files"] == [".env"]
    assert set(res["hosts"]) == {"andijon", "namangan"}
    # Each host got 1 git sync call and 1 secret tar call
    assert len(ssh_calls) == 4
    assert ("andijon", ["https://github.com/Sanjarbek17/demo.git", "side_project/demo", "dev"], False) in ssh_calls
    assert ("namangan", None, True) in ssh_calls


def test_sync_folder_falls_back_to_node_agent_when_ssh_fails(tmp_path, monkeypatch):
    dev = tmp_path / "dev"
    monkeypatch.setattr(gitsync, "DEV", dev)
    monkeypatch.setattr(gitsync, "HERE", tmp_path / "other_here")
    proj = dev / "side_project" / "demo"
    _init_committed_repo(proj, {"app.py": "ok\n"})
    _git(proj, "branch", "dev", "main")
    _git(proj, "remote", "add", "origin", "https://github.com/Sanjarbek17/demo.git")

    monkeypatch.setattr(gitsync, "sync_dev_local", lambda repo: {"status": "up_to_date"})
    monkeypatch.setattr(
        gitsync,
        "_ssh_run",
        lambda *a, **kw: SimpleNamespace(returncode=255, stdout=b"", stderr=b"ssh: Connection timed out"),
    )
    called = []
    monkeypatch.setattr(
        gitsync,
        "follow_dev_on_node_agent",
        lambda host, rel: called.append((host, rel)) or {"ok": True, "status": "agent:pulled", "via": "node_agent"},
    )

    res = gitsync.sync_folder(proj, project="Demo", hosts=("madaniyat",))
    assert called == [("madaniyat", "side_project/demo")]
    assert res["hosts"]["madaniyat"]["git"]["ok"] is True
    assert res["hosts"]["madaniyat"]["git"]["via"] == "node_agent"


def test_auto_enabled_respects_env(monkeypatch):
    monkeypatch.delenv("JARVIS_AUTO_GITSYNC", raising=False)
    # Inside pytest, default is False
    assert gitsync.auto_enabled() is False
    monkeypatch.setenv("JARVIS_AUTO_GITSYNC", "1")
    assert gitsync.auto_enabled() is True
    monkeypatch.setenv("JARVIS_AUTO_GITSYNC", "0")
    assert gitsync.auto_enabled() is False
    assert asyncio.run(gitsync.auto_ensure_project("Unknown")) == []


def test_runner_calls_gitsync_hooks_when_enabled(tmp_path, monkeypatch):
    from core import runner
    from core.board import Ticket

    monkeypatch.setenv("JARVIS_AUTO_GITSYNC", "1")
    monkeypatch.setattr(gitsync, "DEV", tmp_path)
    proj_dir = tmp_path / "demo_proj"
    proj_dir.mkdir()

    seen: list[tuple[str, str]] = []

    async def fake_ensure(project: str):
        seen.append(("ensure", project))
        return []

    async def fake_sync(project: str):
        seen.append(("sync", project))
        return []

    monkeypatch.setattr(gitsync, "auto_ensure_project", fake_ensure)
    monkeypatch.setattr(gitsync, "auto_sync_project", fake_sync)
    monkeypatch.setattr(runner, "project_dirs", lambda p: [proj_dir])
    monkeypatch.setattr(runner, "online", lambda: True)
    monkeypatch.setattr(runner.accounts, "reconcile_local", lambda *a: None)
    monkeypatch.setattr(runner.accounts, "active_email", lambda: "a@b.c")
    monkeypatch.setattr(runner, "_mark_from_sanjar", lambda c: None)
    monkeypatch.setattr(runner, "_set_worker", lambda *a: None)
    monkeypatch.setattr(runner, "close_chrome_of", lambda *a: asyncio.sleep(0))

    async def fake_exec(*cmd, **kw):
        log_f = kw["stdout"]
        log_f.write(b'{"type":"result","result":"all done","is_error":false}\n')
        log_f.flush()
        proc = SimpleNamespace(pid=999999, returncode=0)
        proc.wait = lambda: asyncio.sleep(0, result=0)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    r = runner.Runner(lambda *a: asyncio.sleep(0))
    r._write = lambda *a, **kw: asyncio.sleep(0, result=True)
    card = Ticket(page_id="p1", ref="ref1", project="Demo", title="Test", status="", jarvis="Queued", note="", sprint="", url="")
    asyncio.run(r._work(card))
    assert seen == [("ensure", "Demo"), ("sync", "Demo")]


def test_ssh_run_quotes_args_with_spaces(monkeypatch):
    seen_cmds: list[list[str]] = []

    def fake_run(cmd, **kw):
        seen_cmds.append(cmd)
        return SimpleNamespace(returncode=0, stdout=b"ok", stderr=b"")

    monkeypatch.setattr(gitsync.subprocess, "run", fake_run)
    monkeypatch.setattr(gitsync, "node_ssh_host", lambda h: h)
    gitsync._ssh_run("satira", "echo $1", ["https://github.com/a/b.git", "game/Echoes of the Valley", "dev"])
    assert len(seen_cmds) == 1
    assert seen_cmds[0][-3:] == [
        "https://github.com/a/b.git",
        "'game/Echoes of the Valley'",
        "dev",
    ]


def test_auto_ensure_project_does_not_git_init_non_git_copy_of_other_nodes_project(tmp_path, monkeypatch):
    import asyncio

    folder = tmp_path / "proj"
    folder.mkdir()
    (folder / "a.txt").write_text("x")
    monkeypatch.setattr(gitsync, "DEV", tmp_path)
    monkeypatch.setattr(gitsync, "NODE_NAME", "satira")
    monkeypatch.setattr(gitsync, "reload_projects", lambda: None)
    monkeypatch.setattr(gitsync, "PROJECTS", {"P": {"folders": ["proj"], "host": "namangan"}})
    monkeypatch.setattr(gitsync, "auto_enabled", lambda: True)
    assert asyncio.run(gitsync.auto_ensure_project("P")) == []
    assert not (folder / ".git").exists()


def test_sync_dev_local_updates_every_worktree_on_dev(tmp_path):
    """dev is one ref: a second worktree on dev must not be left with stale files/index (ticket ffd44525)."""
    bare = tmp_path / "github.com" / "Sanjarbek17" / "origin.git"
    bare.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    a = tmp_path / "clone_a"
    _init_committed_repo(a, {"f.txt": "1\n"})
    _git(a, "branch", "dev", "main")
    _git(a, "checkout", "dev")
    _git(a, "remote", "add", "origin", str(bare))
    _git(a, "push", "-u", "origin", "main")
    _git(a, "push", "-u", "origin", "dev")
    b = tmp_path / "clone_b"
    subprocess.run(["git", "clone", "-b", "dev", str(bare), str(b)], check=True, capture_output=True)
    _git(b, "config", "user.name", "Test")
    _git(b, "config", "user.email", "test@example.com")
    (b / "skill.md").write_text("new\n")
    _git(b, "add", "-A")
    _git(b, "commit", "-m", "skill")
    _git(b, "push", "origin", "dev")

    live = tmp_path / "clone_a_live"
    _git(a, "worktree", "add", "--force", str(live), "dev")
    assert gitsync.sync_dev_local(live)["status"] == "pulled"
    assert (live / "skill.md").exists()
    assert (a / "skill.md").exists()
    assert _git(a, "status", "--porcelain").stdout == ""
    assert _git(live, "status", "--porcelain").stdout == ""


def test_auto_sync_project_also_syncs_the_jarvis_repo(monkeypatch):
    """A finished Jarvis App ticket's web/ change lives in the Jarvis repo: it must be synced to the serving checkouts."""
    synced, told = [], []
    monkeypatch.setattr(gitsync, "auto_enabled", lambda: True)
    monkeypatch.setattr(gitsync, "sync_project", lambda p, *a, **k: synced.append(p) or [{"ok": True}])

    async def fake_tell(p, folders=None):
        told.append(p)

    monkeypatch.setattr(gitsync, "tell_mac_to_follow", fake_tell)
    asyncio.run(gitsync.auto_sync_project("Jarvis App"))
    assert synced == ["Jarvis App", "Jarvis"] and told == ["Jarvis App", "Jarvis"]
    synced.clear()
    asyncio.run(gitsync.auto_sync_project("Jarvis"))
    assert synced == ["Jarvis"]


def test_secrets_fall_back_to_node_agent_when_ssh_fails(tmp_path, monkeypatch):
    """ticket c866354b: a blocked SSH no longer drops the secret files silently."""
    import subprocess
    from core import gitsync
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".env").write_text("A=1")
    monkeypatch.setattr(gitsync, "_ssh_run", lambda *a, **k: subprocess.CompletedProcess([], 255, b"", b"Host key verification failed"))
    sent = {}
    monkeypatch.setattr(gitsync, "sync_secrets_to_node_agent",
                        lambda host, rel, blob, n: sent.update(host=host, rel=rel, n=n) or {"ok": True, "count": n, "via": "node_agent"})
    res = gitsync.sync_secrets_to_ssh_host("madaniyat", "proj", tmp_path, [Path("sub/.env")])
    assert res["ok"] and res["via"] == "node_agent" and sent == {"host": "madaniyat", "rel": "proj", "n": 1}
    monkeypatch.setattr(gitsync, "sync_secrets_to_node_agent", lambda *a: {"ok": False, "count": 0, "error": "down"})
    res = gitsync.sync_secrets_to_ssh_host("madaniyat", "proj", tmp_path, [Path("sub/.env")])
    assert not res["ok"] and "Host key" in res["error"] and "down" in res["error"]


def test_unpack_secrets_writes_nested_files_600(tmp_path):
    from core import filesync, gitsync
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / ".env").write_text("A=1")
    import base64
    blob = base64.b64encode(gitsync.pack_secrets_tar(src, [Path("sub/.env")])).decode()
    dest = tmp_path / "dev" / "proj"
    assert filesync.unpack_secrets(dest, blob) == ["sub/.env"]
    assert (dest / "sub" / ".env").read_text() == "A=1" and oct((dest / "sub" / ".env").stat().st_mode & 0o777) == "0o600"
