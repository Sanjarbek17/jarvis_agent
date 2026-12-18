"""Tests for scripts/theater_preview.py (isolated Tailscale preview for Theater)."""
import json
import subprocess

from scripts import theater_preview


def test_detect_tailscale_ip_from_cli(monkeypatch):
    def fake_run(cmd, **kw):
        if cmd[:3] == ["tailscale", "ip", "-4"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="100.64.0.9\n", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr(theater_preview, "_run", fake_run)
    assert theater_preview.detect_tailscale_ip() == "100.64.0.9"


def test_detect_tailscale_ip_falls_back_to_ip_addr(monkeypatch):
    def fake_run(cmd, **kw):
        if cmd[:2] == ["ip", "-4"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="4: tailscale0    inet 100.64.0.3/32 scope global tailscale0\\n", stderr=""
            )
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr(theater_preview, "_run", fake_run)
    assert theater_preview.detect_tailscale_ip() == "100.64.0.3"


def test_allocate_port_skips_reserved_and_busy_ports(monkeypatch):
    monkeypatch.setattr(theater_preview, "_port_in_use", lambda p, hosts=("127.0.0.1",): p == 8427)
    assert theater_preview.allocate_port(range(8427, 8432)) == 8428
    assert theater_preview.allocate_port(range(8227, 8230)) == 8229


def test_start_status_and_stop_preview_isolated_from_production(tmp_path, monkeypatch):
    bdir = tmp_path / "madaniyat_backend"
    fdir = tmp_path / "Design system pills"
    bdir.mkdir()
    fdir.mkdir()
    (bdir / "requirements.txt").write_text("fastapi==0.115.0\n")
    (bdir / "Dockerfile").write_text("FROM python:3.14-slim\n")
    (fdir / "node_modules" / "express").mkdir(parents=True)
    (fdir / "package-lock.json").write_text("{}")
    (fdir / "node_modules" / ".package-lock.json").write_text("{}")
    (fdir / "server.js").write_text("// stub\n")

    state_file = tmp_path / "state" / "theater_preview.json"
    unit_dir = tmp_path / "systemd_user"
    log_dir = tmp_path / "logs"
    monkeypatch.setattr(theater_preview, "STATE_FILE", state_file)
    monkeypatch.setattr(theater_preview, "UNIT_DIR", unit_dir)
    monkeypatch.setattr(theater_preview, "LOG_DIR", log_dir)
    monkeypatch.setattr(theater_preview, "NODE_NAME", "satira")
    monkeypatch.setattr(theater_preview, "detect_tailscale_ip", lambda: "100.64.0.9")
    monkeypatch.setattr(theater_preview, "detect_tailscale_dns", lambda ip: "satira.mesh.internal")
    monkeypatch.setattr(theater_preview, "_port_in_use", lambda p, hosts=("127.0.0.1",): False)
    monkeypatch.setattr(theater_preview, "_wait_http", lambda url, timeout=45.0: (True, 200))
    monkeypatch.setattr(theater_preview, "_http_status", lambda url, timeout=2.0: (True, 200, "ok"))

    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if cmd[:4] == ["docker", "run", "--rm", "--entrypoint"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="fastapi==0.115.0\n", stderr="")
        if cmd[:3] == ["docker", "inspect", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="false", stderr="")
        if cmd[:3] == ["git", "-C", str(bdir)] and cmd[3] == "rev-parse":
            return subprocess.CompletedProcess(cmd, 0, stdout="dev\n" if "--abbrev-ref" in cmd else "abc1234\n", stderr="")
        if cmd[:3] == ["git", "-C", str(fdir)] and cmd[3] == "rev-parse":
            return subprocess.CompletedProcess(cmd, 0, stdout="dev\n" if "--abbrev-ref" in cmd else "def5678\n", stderr="")
        if cmd[:3] == ["systemctl", "--user", "status"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:4] == ["docker", "exec", theater_preview.DB_CONTAINER, "psql"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="0\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(theater_preview, "_run", fake_run)
    monkeypatch.setattr(theater_preview.shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("node", "systemctl") else None)

    res = theater_preview.start_preview(backend_dir=bdir, frontend_dir=fdir)
    assert res["ok"] is True
    assert res["node"] == "satira"
    assert res["tailscale_ip"] == "100.64.0.9"
    assert res["url"] == "http://100.64.0.9:8428"
    assert res["mesh_url"] == "http://satira.mesh.internal:8428"
    assert res["backend_port"] == 8427
    assert res["frontend_port"] == 8428
    assert res["backend_health"] == 200
    assert res["frontend_health"] == 200
    assert res["proxy_health"] == 200
    assert res["seeded"] is True
    assert res["login_user"] == "preview_admin"
    assert len(res["login_password"]) >= 12

    unit_text = (unit_dir / theater_preview.FRONTEND_UNIT).read_text()
    assert "Environment=HOST=100.64.0.9" in unit_text
    assert "Environment=PORT=8428" in unit_text
    assert "Environment=BACKEND_HOST=127.0.0.1" in unit_text
    assert "Environment=BACKEND_PORT=8427" in unit_text

    backend_run = next(c for c in calls if c[:3] == ["docker", "run", "-d"] and theater_preview.BACKEND_CONTAINER in c)
    assert "127.0.0.1:8427:8000" in backend_run
    assert "ROLE=" in backend_run
    assert "PUBLIC_MEDIA_BASE_URL=http://100.64.0.9:8428" in backend_run

    st = theater_preview.status_preview()
    assert st["running"] is True
    assert st["url"] == "http://100.64.0.9:8428"

    stopped = theater_preview.stop_preview()
    assert stopped["stopped"] is True
    saved = json.loads(state_file.read_text())
    assert saved["url"] == "http://100.64.0.9:8428"


def test_resolve_preview_checkout_uses_dev_worktree_when_repo_is_on_release_tag(tmp_path, monkeypatch):
    repo = tmp_path / "madaniyat_backend"
    repo.mkdir()
    git = lambda *args: subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    git("init", "-b", "dev")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    (repo / "app.txt").write_text("v1\n")
    (repo / ".gitignore").write_text(".env\n")
    git("add", "app.txt", ".gitignore")
    git("commit", "-m", "v1")
    git("tag", "v2026.12.25")
    (repo / "app.txt").write_text("v2-dev\n")
    git("add", "app.txt")
    git("commit", "-m", "v2 on dev")
    dev_sha = git("rev-parse", "dev").stdout.strip()
    git("checkout", "-q", "v2026.12.25")
    (repo / ".env").write_text("SECRET_KEY=prod-secret\n")

    wt_root = tmp_path / "worktrees"
    monkeypatch.setattr(theater_preview, "PREVIEW_WORKTREES_DIR", wt_root)

    resolved, branch = theater_preview._resolve_preview_checkout(repo, "backend")
    assert branch == "dev"
    assert resolved == wt_root / "backend"
    assert (resolved / "app.txt").read_text() == "v2-dev\n"
    assert not (resolved / ".env").exists()
    assert git("rev-parse", "HEAD").stdout.strip() != dev_sha
    assert (repo / "app.txt").read_text() == "v1\n"

    (repo / "app.txt").write_text("dirty-local-edit\n")
    dirty_resolved, _ = theater_preview._resolve_preview_checkout(repo, "backend")
    assert dirty_resolved == repo


def test_resolve_preview_checkout_uses_origin_dev_when_local_dev_missing_or_behind(tmp_path, monkeypatch):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "dev", str(origin)], check=True, capture_output=True)

    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(origin), str(seed)], check=True, capture_output=True)
    sgit = lambda *args: subprocess.run(["git", "-C", str(seed), *args], check=True, capture_output=True, text=True)
    sgit("config", "user.name", "Test")
    sgit("config", "user.email", "test@example.com")
    (seed / "app.txt").write_text("v1\n")
    sgit("add", "app.txt")
    sgit("commit", "-m", "v1")
    sgit("tag", "v1.0")
    sgit("push", "-u", "origin", "dev", "--tags")

    server_repo = tmp_path / "madaniyat_backend"
    subprocess.run(["git", "clone", str(origin), str(server_repo)], check=True, capture_output=True)
    rgit = lambda *args: subprocess.run(["git", "-C", str(server_repo), *args], check=True, capture_output=True, text=True)
    rgit("checkout", "-q", "v1.0")
    rgit("branch", "-D", "dev")  # simulate theatre server with only origin/dev, no local dev branch

    # Push a newer commit to origin/dev
    (seed / "app.txt").write_text("v2-origin-dev\n")
    sgit("add", "app.txt")
    sgit("commit", "-m", "v2")
    sgit("push", "origin", "dev")

    wt_root = tmp_path / "worktrees"
    monkeypatch.setattr(theater_preview, "PREVIEW_WORKTREES_DIR", wt_root)

    resolved, branch = theater_preview._resolve_preview_checkout(server_repo, "backend")
    assert branch == "dev"
    assert resolved == wt_root / "backend"
    assert (resolved / "app.txt").read_text() == "v2-origin-dev\n"
    assert (server_repo / "app.txt").read_text() == "v1\n"


def test_docker_frontend_mounts_symlinked_node_modules_and_unlinks_when_stale(tmp_path, monkeypatch):
    real_nm = tmp_path / "shared_nm"
    (real_nm / "express").mkdir(parents=True)
    (real_nm / ".package-lock.json").write_text("{}")

    fdir = tmp_path / "portal_wt"
    fdir.mkdir()
    (fdir / "package-lock.json").write_text("{}")
    (fdir / "server.js").write_text("// stub\n")
    (fdir / "node_modules").symlink_to(real_nm)

    # Make shared_nm look fresh relative to package-lock.json
    import os
    lock_mtime = (fdir / "package-lock.json").stat().st_mtime
    os.utime(real_nm / ".package-lock.json", (lock_mtime + 10, lock_mtime + 10))

    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(theater_preview, "_run", fake_run)
    monkeypatch.setattr(theater_preview.shutil, "which", lambda name: None)

    mode = theater_preview._start_frontend(fdir, "100.64.0.9", 8428, 8427)
    assert mode == "docker"
    run_cmd = next(c for c in calls if c[:3] == ["docker", "run", "-d"])
    assert f"{real_nm.resolve()}:/portal/node_modules:ro" in run_cmd

    # Now make package-lock.json newer than installed_lock -> symlink must be unlinked before npm ci
    os.utime(fdir / "package-lock.json", (lock_mtime + 50, lock_mtime + 50))
    npm_calls = []

    def fake_npm_run(cmd, **kw):
        npm_calls.append(cmd)
        assert not (fdir / "node_modules").is_symlink()
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(theater_preview, "_run", fake_npm_run)
    monkeypatch.setattr(theater_preview.shutil, "which", lambda name: "/usr/bin/npm" if name == "npm" else None)
    theater_preview._ensure_node_modules(fdir)
    assert ["npm", "ci", "--omit=dev"] in npm_calls


def test_resolve_repo_dir_clones_default_when_missing_and_rejects_explicit_missing(tmp_path, monkeypatch):
    missing_explicit = tmp_path / "explicit_missing"
    try:
        theater_preview._resolve_repo_dir(missing_explicit, tmp_path / "default_fe", "frontend", "Frontend")
        assert False, "expected FileNotFoundError"
    except FileNotFoundError:
        pass

    default_fe = tmp_path / "Design system pills"
    cloned = []

    def fake_run(cmd, **kw):
        cloned.append(cmd)
        if cmd[:2] == ["git", "clone"]:
            default_fe.mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr(theater_preview, "_run", fake_run)
    got = theater_preview._resolve_repo_dir(None, default_fe, "frontend", "Frontend")
    assert got == default_fe.resolve()
    assert cloned and cloned[0][2] == theater_preview.DEFAULT_REPO_URLS["frontend"]


def test_main_delegates_to_node_agent_when_docker_unavailable(monkeypatch, capsys):
    monkeypatch.setattr(theater_preview.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        theater_preview,
        "_via_local_node_agent",
        lambda action, payload=None: {"ok": True, "url": "http://100.64.0.9:8428", "action": action},
    )
    monkeypatch.setattr("sys.argv", ["theater_preview.py", "status"])
    assert theater_preview.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["url"] == "http://100.64.0.9:8428"


def test_node_agent_theater_preview_route_auth_and_dispatch(monkeypatch):
    from starlette.testclient import TestClient
    from scripts import node_agent
    from core import cluster

    monkeypatch.setattr(cluster, "verify_bearer", lambda auth: auth == "Bearer secret-tok")
    monkeypatch.setattr(node_agent.theater_preview, "status_preview", lambda: {"ok": True, "running": True, "url": "http://100.64.0.5:8428"})

    class StubOps:
        node_name = "satira"
        started_at = 0.0
        def is_jarvis_running(self): return False
        def has_session(self): return True
        def now(self): return 100.0

    client = TestClient(node_agent.build_app(StubOps()))
    unauth = client.post("/theater/preview", json={"action": "status"})
    assert unauth.status_code == 401

    ok = client.post("/theater/preview", json={"action": "status"}, headers={"Authorization": "Bearer secret-tok"})
    assert ok.status_code == 200
    assert ok.json()["url"] == "http://100.64.0.5:8428"
