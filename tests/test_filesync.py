"""A ticket's .env files and non-git folders reach worker nodes through the node agent, not ssh/rsync (ticket 470a5b11):
the fleet's SSH policy blocks most server -> server SSH, so with a theatre server holding Jarvis the old copies failed."""
import asyncio
import base64
import io
import subprocess
import tarfile
from unittest.mock import AsyncMock

import pytest
from starlette.testclient import TestClient

from core import filesync, remote
from scripts import node_agent


def test_env_round_trip_skips_example_and_is_private(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / ".env").write_text("A=1\n")
    (src / ".env.local").write_text("B=2\n")
    (src / ".env.example").write_text("A=\n")
    (src / "main.py").write_text("print()\n")
    dst = tmp_path / "dst"
    assert filesync.unpack_env(dst, filesync.pack_env(src)) == [".env", ".env.local"]
    assert (dst / ".env").read_text() == "A=1\n"
    assert (dst / ".env").stat().st_mode & 0o777 == 0o600
    assert not (dst / ".env.example").exists() and not (dst / "main.py").exists()


def test_mirror_tree_acts_like_rsync_delete_with_excludes(tmp_path):
    src = tmp_path / "src"
    (src / "lib").mkdir(parents=True)
    (src / "lib" / "a.txt").write_text("new")
    (src / "keep.md").write_text("k")
    (src / "node_modules").mkdir()
    (src / "node_modules" / "big.js").write_text("x")
    (src / ".env").write_text("SECRET=1")
    dst = tmp_path / "dst"
    (dst / "lib").mkdir(parents=True)
    (dst / "lib" / "a.txt").write_text("old")
    (dst / "lib" / "gone.txt").write_text("stale")
    (dst / "olddir").mkdir()
    (dst / "olddir" / "x").write_text("stale")
    (dst / ".venv").mkdir()
    (dst / ".venv" / "py").write_text("local")
    (dst / ".env").write_text("THEIRS=1")

    assert filesync.mirror_tree(dst, filesync.pack_tree(src)) == 2
    assert (dst / "lib" / "a.txt").read_text() == "new"
    assert (dst / "keep.md").exists()
    assert not (dst / "lib" / "gone.txt").exists() and not (dst / "olddir").exists()
    assert (dst / ".venv" / "py").read_text() == "local"            # excluded: left alone
    assert (dst / ".env").read_text() == "THEIRS=1"                  # secrets only travel via pack_env
    assert not (dst / "node_modules").exists()


def test_unsafe_archive_is_refused(tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("../escape.txt")
        info.size = 2
        tar.addfile(info, io.BytesIO(b"hi"))
    with pytest.raises(tarfile.TarError):
        filesync.mirror_tree(tmp_path / "dst", base64.b64encode(buf.getvalue()).decode())
    assert not (tmp_path / "escape.txt").exists()


def test_node_agent_file_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
    monkeypatch.setattr(node_agent, "supervisor_tick", AsyncMock(return_value="off"))   # never asks the real nodes
    monkeypatch.setattr(node_agent, "DEV", tmp_path / "dev")
    (tmp_path / "dev").mkdir()
    src = tmp_path / "local"
    src.mkdir()
    (src / ".env").write_text("TOKEN=x\n")
    (src / "anim.mp4").write_bytes(b"\x00\x01")
    ops = node_agent.ClusterOps(node_name="namangan", is_jarvis_running=lambda: False)
    with TestClient(node_agent.build_app(ops)) as client:
        h = {"Authorization": "Bearer cluster-tok"}
        assert client.post("/workers/files/put", json={"rel": "p", "mode": "env", "tar_b64": filesync.pack_env(src)}).status_code == 401
        r = client.post("/workers/files/put", json={"rel": "p", "mode": "env", "tar_b64": filesync.pack_env(src)}, headers=h)
        assert r.json() == {"ok": True, "written": [".env"]}
        r = client.post("/workers/files/put", json={"rel": "p", "mode": "tree", "tar_b64": filesync.pack_tree(src)}, headers=h)
        assert r.json() == {"ok": True, "files": 1}
        assert (tmp_path / "dev" / "p" / "anim.mp4").read_bytes() == b"\x00\x01"
        assert (tmp_path / "dev" / "p" / ".env").read_text() == "TOKEN=x\n"
        bad = client.post("/workers/files/put", json={"rel": "../outside", "mode": "env", "tar_b64": filesync.pack_env(src)}, headers=h)
        assert bad.json()["ok"] is False and not (tmp_path / "outside").exists()
        g = client.post("/workers/files/get", json={"rel": "p"}, headers=h).json()
        assert g["ok"]
        back = tmp_path / "back"
        filesync.mirror_tree(back, g["tar_b64"])
        assert (back / "anim.mp4").exists() and not (back / ".env").exists()
    rpc = asyncio.run(node_agent.rpc_cli("POST", "/workers/files/get", b'{"rel": "p"}'))
    assert rpc["ok"] and rpc["tar_b64"]


def test_sync_to_remote_goes_through_the_node_agent(tmp_path, monkeypatch):
    dev = tmp_path / "dev"
    (dev / "proj").mkdir(parents=True)
    (dev / "proj" / ".env").write_text("K=v\n")
    (dev / "proj" / "notes.txt").write_text("n")
    monkeypatch.setattr(remote, "DEV", dev)
    calls = []

    async def fake_call(host, method, path, payload=None, timeout=20.0):
        calls.append((host, path, payload["mode"] if payload else None))
        return {"ok": True, "written": [".env"], "files": 1}

    async def no_ssh(*a, **kw):
        raise AssertionError("must not use ssh")

    monkeypatch.setattr(remote, "call_node", fake_call)
    monkeypatch.setattr(remote.asyncio, "create_subprocess_exec", no_ssh)
    origins, non_git = asyncio.run(remote.sync_to_remote("namangan", ["proj"]))
    assert (origins, non_git) == ({}, ["proj"])
    assert calls == [("namangan", "/workers/files/put", "tree"), ("namangan", "/workers/files/put", "env")]
    assert asyncio.run(remote.sync_env_files("namangan", ["proj"])) == ["proj/.env"]


def _init_repo_with_worktree(repo, wt):
    repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    (repo / "a.txt").write_text("hi\n")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "wt", str(wt)], check=True)


def test_sync_env_files_skips_jarvis_repo_and_worktree(tmp_path, monkeypatch):
    dev = tmp_path / "dev"
    jarvis = dev / "side_project" / "projects" / "jarvis"
    wt = dev / "side_project" / "projects" / "jarvis-wt-1"
    _init_repo_with_worktree(jarvis, wt)
    (jarvis / ".env").write_text("JARVIS_NODE_NAME=satira\n")
    (jarvis / "sub").mkdir()
    (jarvis / "sub" / ".env").write_text("SUB=1\n")
    (wt / ".env").write_text("JARVIS_NODE_NAME=satira\n")
    other = dev / "side_project" / "other"
    other.mkdir(parents=True)
    (other / ".env").write_text("OTHER=1\n")

    monkeypatch.setattr(remote, "DEV", dev)
    monkeypatch.setattr(remote, "HERE", jarvis)
    sent = []

    async def fake_call(host, method, path, payload=None, timeout=20.0):
        sent.append((host, payload["rel"]))
        return {"ok": True, "written": [".env"]}

    monkeypatch.setattr(remote, "call_node", fake_call)
    synced = asyncio.run(
        remote.sync_env_files(
            "namangan",
            [
                "side_project/projects/jarvis",
                "side_project/projects/jarvis/sub",
                "side_project/projects/jarvis-wt-1",
                "side_project/other",
            ],
        )
    )
    assert sent == [("namangan", "side_project/other")]
    assert synced == ["side_project/other/.env"]


def test_worker_files_put_skips_jarvis_repo_and_refuses_tree(tmp_path, monkeypatch):
    dev = tmp_path / "dev"
    jarvis = dev / "side_project" / "projects" / "jarvis"
    wt = dev / "side_project" / "projects" / "jarvis-wt-1"
    _init_repo_with_worktree(jarvis, wt)
    (jarvis / ".env").write_text("JARVIS_NODE_NAME=namangan\n")
    (jarvis / "sub").mkdir()
    (jarvis / "sub" / ".env").write_text("KEEP=1\n")

    src = tmp_path / "from_madaniyat"
    src.mkdir()
    (src / ".env").write_text("JARVIS_NODE_NAME=madaniyat\n")
    (src / "other.txt").write_text("overwrite\n")

    monkeypatch.setattr(node_agent, "DEV", dev)
    monkeypatch.setattr(node_agent, "HERE", jarvis)

    env_b64 = filesync.pack_env(src)
    for rel in ("side_project/projects/jarvis", "side_project/projects/jarvis/sub", "side_project/projects/jarvis-wt-1"):
        res = node_agent.worker_files_put({"rel": rel, "mode": "env", "tar_b64": env_b64})
        assert res == {"ok": True, "written": [], "skipped": "jarvis"}

    assert (jarvis / ".env").read_text() == "JARVIS_NODE_NAME=namangan\n"
    assert (jarvis / "sub" / ".env").read_text() == "KEEP=1\n"
    assert not (wt / ".env").exists()

    tree_res = node_agent.worker_files_put({"rel": "side_project/projects/jarvis", "mode": "tree", "tar_b64": filesync.pack_tree(src)})
    assert tree_res["ok"] is False
    assert (jarvis / "a.txt").read_text() == "hi\n"
    assert not (jarvis / "other.txt").exists()


def test_mirror_tree_refuses_git_checkout(tmp_path):
    """Ticket 163d8705: mirroring into a git checkout deleted ~9k tracked files and overwrote .gitignore."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text("x")
    dst = tmp_path / "dst"
    (dst / ".git").mkdir(parents=True)
    (dst / "tracked.py").write_text("keep")
    (dst / ".gitignore").write_text("mine")
    with pytest.raises(filesync.GitCheckoutError):
        filesync.mirror_tree(dst, filesync.pack_tree(src))
    assert (dst / "tracked.py").read_text() == "keep"
    assert (dst / ".gitignore").read_text() == "mine"
    assert not (dst / "app.py").exists()


def test_is_git_checkout_sees_parent_repo(tmp_path):
    dev = tmp_path / "dev"
    (dev / "repo" / ".git").mkdir(parents=True)
    (dev / "repo" / "sub").mkdir()
    (dev / "plain").mkdir()
    assert filesync.is_git_checkout(dev / "repo")
    assert filesync.is_git_checkout(dev / "repo" / "sub")
    assert not filesync.is_git_checkout(dev / "plain")


def test_git_repo_without_origin_is_neither_mirrored_nor_silently_skipped(tmp_path, monkeypatch):
    """Ticket ce35f75e: a git repo with no origin was classed non-git and mirrored over the node's real checkout."""
    import asyncio
    import subprocess
    from core import remote
    dev = tmp_path / "dev"
    for name in ("local_only", "plain"):
        (dev / name).mkdir(parents=True)
        (dev / name / "f.txt").write_text("x")
    subprocess.run(["git", "init", "-q", str(dev / "local_only")], check=True)
    monkeypatch.setattr(remote, "DEV", dev)
    assert remote.local_only_repos(["local_only", "plain"]) == ["local_only"]
    assert remote.discover_project_repos(["local_only", "plain"]) == ({}, ["plain"])
    with pytest.raises(remote.LocalOnlyRepoError):
        asyncio.run(remote.sync_to_remote("satira", ["local_only"]))
