#!/usr/bin/env python3
"""Manage an isolated Tailscale local preview of Theater (backend + frontend).

Runs on whichever server executed the Theater ticket (Namangan or any failover
cluster node), without touching production containers/ports (8227, 8228, 5232,
3000) or exposing public domains.

Usage:
  .venv/bin/python scripts/theater_preview.py start
  .venv/bin/python scripts/theater_preview.py status
  .venv/bin/python scripts/theater_preview.py stop [--remove-volume]
"""
import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from core.config import DEV, NODE_NAME, STATE  # noqa: E402

STATE_FILE = STATE / "theater_preview.json"
PREVIEW_WORKTREES_DIR = STATE.parent / "theater_preview"
LOG_DIR = Path.home() / "var" / "hosted" / "logs"
UNIT_DIR = Path.home() / ".config" / "systemd" / "user"
FRONTEND_UNIT = "jarvis-theater-preview-frontend.service"

DOCKER_NETWORK = "madaniyat_preview_net"
DB_CONTAINER = "madaniyat_preview_db"
DB_VOLUME = "madaniyat_preview_pgdata"
BACKEND_CONTAINER = "madaniyat_preview_backend"
MEDIA_VOLUME = "madaniyat_preview_media"
FRONTEND_CONTAINER = "madaniyat_preview_frontend"
PREVIEW_IMAGE = "madaniyat_backend:preview"
BASE_BACKEND_IMAGES = ("sanjarbek1718/madaniyat_backend:latest", "mirror.gcr.io/sanjarbek1718/madaniyat_backend:latest")
POSTGRES_IMAGES = ("postgres:16-alpine", "mirror.gcr.io/library/postgres:16-alpine")

BACKEND_PORT_RANGE = range(8427, 8450)
FRONTEND_PORT_RANGE = range(8428, 8500)
RESERVED_PORTS = frozenset({3000, 5232, 8227, 8228, 8780, 8790, 8880})

DEFAULT_BACKEND_DIR = DEV / "backend" / "madaniyat_backend"
DEFAULT_FRONTEND_DIR = DEV / "frontend" / "Design system pills"
DEFAULT_REPO_URLS = {
    "backend": "https://github.com/bhgroupai/madaniyat_backend.git",
    "frontend": "https://github.com/bhgroupai/madaniyat-portal.git",
}


def _read_state() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _write_state(data: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(STATE_FILE)


def _run(
    cmd: list[str],
    cwd: Path | None = None,
    timeout: float = 120.0,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    kwargs: dict = {
        "cwd": str(cwd) if cwd else None,
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "check": check,
    }
    if env is not None:
        kwargs["env"] = env
    return subprocess.run(cmd, **kwargs)


def _git_auth_env() -> dict[str, str] | None:
    try:
        from core import gitsync
        return gitsync._git_env()
    except Exception:
        return None


def detect_tailscale_ip() -> str:
    """Return this server's Tailscale IPv4 address (100.x), or 127.0.0.1 if unavailable."""
    for cmd in (["tailscale", "ip", "-4"], [str(HERE / "scripts" / "ts.sh"), "ip", "-4"]):
        with contextlib.suppress(Exception):
            r = _run(cmd, timeout=5.0, check=False)
            if r.returncode == 0:
                for line in r.stdout.splitlines():
                    ip = line.strip()
                    if re.match(r"^100\.\d+\.\d+\.\d+$", ip):
                        return ip
    with contextlib.suppress(Exception):
        r = _run(["ip", "-4", "-o", "addr", "show", "dev", "tailscale0"], timeout=5.0, check=False)
        if r.returncode == 0:
            m = re.search(r"\binet\s+(100\.\d+\.\d+\.\d+)/", r.stdout)
            if m:
                return m.group(1)
    return "127.0.0.1"


def detect_tailscale_dns(ip: str) -> str:
    """Return this node's Tailscale DNS name without trailing dot if available."""
    with contextlib.suppress(Exception):
        r = _run(["tailscale", "status", "--json"], timeout=5.0, check=False)
        if r.returncode == 0 and r.stdout.strip():
            data = json.loads(r.stdout)
            dns = str((data.get("Self") or {}).get("DNSName") or "").strip().rstrip(".")
            if dns:
                return dns
    if ip.startswith("100.") and NODE_NAME:
        return f"{NODE_NAME}.mesh.internal"
    return ""


def _port_in_use(port: int, hosts: tuple[str, ...] = ("127.0.0.1",)) -> bool:
    for host in hosts:
        if not host:
            continue
        with contextlib.suppress(OSError):
            with socket.create_connection((host, port), timeout=0.25):
                return True
    return False


def allocate_port(port_range: range, preferred: int | None = None, hosts: tuple[str, ...] = ("127.0.0.1",), exclude: set[int] = ()) -> int:
    """Return `preferred` if available, else the first free unreserved port in `port_range`."""
    blocked = set(RESERVED_PORTS) | set(exclude)
    if preferred is not None:
        if preferred in blocked:
            raise ValueError(f"Port {preferred} is reserved")
        if _port_in_use(preferred, hosts):
            raise RuntimeError(f"Requested port {preferred} is already in use")
        return int(preferred)
    for port in port_range:
        if port not in blocked and not _port_in_use(port, hosts):
            return port
    raise RuntimeError(f"No free ports available in {port_range.start}-{port_range.stop - 1}")


def _http_status(url: str, timeout: float = 2.0) -> tuple[bool, int, str]:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(512).decode("utf-8", errors="replace")
            return resp.status < 500, resp.status, body
    except urllib.error.HTTPError as e:
        return e.code < 500, e.code, ""
    except Exception:
        return False, 0, ""


def _wait_http(url: str, timeout: float = 45.0) -> tuple[bool, int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ok, code, _ = _http_status(url, timeout=2.0)
        if ok and code == 200:
            return True, code
        time.sleep(0.75)
    ok, code, _ = _http_status(url, timeout=2.0)
    return ok, code


def _git_head(repo: Path) -> str:
    with contextlib.suppress(Exception):
        r = _run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"], timeout=5.0, check=False)
        if r.returncode == 0:
            return r.stdout.strip()
    return ""


def _git_branch(repo: Path) -> str:
    with contextlib.suppress(Exception):
        r = _run(["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"], timeout=5.0, check=False)
        if r.returncode == 0:
            return r.stdout.strip()
    return ""


def _resolve_target_sha(repo_dir: Path, target_ref: str) -> str:
    """Resolve `target_ref` across local branch, `origin/<target_ref>`, or general ref (newest if both exist)."""
    local_r = _run(["git", "-C", str(repo_dir), "rev-parse", "--verify", f"refs/heads/{target_ref}"], timeout=5.0, check=False)
    remote_r = _run(["git", "-C", str(repo_dir), "rev-parse", "--verify", f"refs/remotes/origin/{target_ref}"], timeout=5.0, check=False)
    local_sha = local_r.stdout.strip() if local_r.returncode == 0 else ""
    remote_sha = remote_r.stdout.strip() if remote_r.returncode == 0 else ""
    if local_sha and remote_sha:
        if local_sha == remote_sha:
            return local_sha
        anc = _run(
            ["git", "-C", str(repo_dir), "merge-base", "--is-ancestor", local_sha, remote_sha],
            timeout=5.0,
            check=False,
        )
        return remote_sha if anc.returncode == 0 else local_sha
    if local_sha or remote_sha:
        return local_sha or remote_sha
    direct = _run(["git", "-C", str(repo_dir), "rev-parse", "--verify", target_ref], timeout=5.0, check=False)
    return direct.stdout.strip() if direct.returncode == 0 else ""


def _resolve_preview_checkout(repo_dir: Path, slot: str, target_ref: str = "dev") -> tuple[Path, str]:
    """Return `(checkout_dir, branch_label)` for previewing `target_ref` without disturbing production checkouts.

    On theatre servers `backend/madaniyat_backend` runs production from a detached release tag (e.g.
    `v2026.12.25`) with a production `.env` and often has `origin/dev` without a local `dev` branch.
    Using a detached worktree of `dev` / `origin/dev` keeps the preview on the merged `dev` code and
    prevents `.env` from leaking into the preview container, unless `repo_dir` has uncommitted tracked
    changes (explicitly testing local edits).
    """
    if not (repo_dir / ".git").exists():
        return repo_dir, _git_branch(repo_dir)

    dirty = _run(["git", "-C", str(repo_dir), "status", "--porcelain", "--untracked-files=no"], timeout=5.0, check=False)
    if dirty.returncode == 0 and dirty.stdout.strip():
        return repo_dir, _git_branch(repo_dir)

    origin_r = _run(["git", "-C", str(repo_dir), "remote", "get-url", "origin"], timeout=5.0, check=False)
    if origin_r.returncode == 0 and origin_r.stdout.strip():
        _run(
            ["git", "-C", str(repo_dir), "fetch", "--prune", "origin"],
            timeout=20.0,
            check=False,
            env=_git_auth_env(),
        )

    dev_sha = _resolve_target_sha(repo_dir, target_ref)
    if not dev_sha:
        return repo_dir, _git_branch(repo_dir)

    head_r = _run(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], timeout=5.0, check=False)
    head_sha = head_r.stdout.strip() if head_r.returncode == 0 else ""
    if slot == "frontend" and head_sha == dev_sha:
        return repo_dir, target_ref

    wt = PREVIEW_WORKTREES_DIR / slot
    wt.parent.mkdir(parents=True, exist_ok=True)
    _run(["git", "-C", str(repo_dir), "worktree", "prune"], timeout=10.0, check=False)

    reused = False
    if (wt / ".git").exists():
        co = _run(["git", "-C", str(wt), "checkout", "--force", "--detach", dev_sha], timeout=15.0, check=False)
        reused = co.returncode == 0
    if not reused:
        if wt.exists():
            _run(["git", "-C", str(repo_dir), "worktree", "remove", "--force", str(wt)], timeout=15.0, check=False)
            if wt.exists():
                shutil.rmtree(wt, ignore_errors=True)
        _run(["git", "-C", str(repo_dir), "worktree", "add", "--force", "--detach", str(wt), dev_sha], timeout=20.0)

    if slot == "frontend":
        src_nm = repo_dir / "node_modules"
        dst_nm = wt / "node_modules"
        if src_nm.is_dir() and not dst_nm.exists():
            with contextlib.suppress(OSError):
                dst_nm.symlink_to(src_nm)
    return wt, target_ref


def _docker_image_exists(image: str) -> bool:
    r = _run(["docker", "image", "inspect", image], timeout=10.0, check=False)
    return r.returncode == 0


def _first_existing_image(candidates: tuple[str, ...]) -> str:
    for img in candidates:
        if _docker_image_exists(img):
            return img
    return candidates[0]


def _file_sha256(path: Path) -> str:
    if not path.is_file():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _deps_signature(backend_dir: Path) -> str:
    h = hashlib.sha256()
    for name in ("Dockerfile", "requirements.txt"):
        p = backend_dir / name
        h.update(name.encode())
        h.update(p.read_bytes() if p.is_file() else b"")
    return h.hexdigest()


def _ensure_backend_image(backend_dir: Path, state: dict, rebuild: bool = False) -> str:
    sig = _deps_signature(backend_dir)
    if not rebuild and _docker_image_exists(PREVIEW_IMAGE) and state.get("backend_deps_sig") == sig:
        return PREVIEW_IMAGE

    base = _first_existing_image(BASE_BACKEND_IMAGES)
    if not rebuild and _docker_image_exists(base):
        req_local = _file_sha256(backend_dir / "requirements.txt")
        r = _run(["docker", "run", "--rm", "--entrypoint", "cat", base, "/app/requirements.txt"], timeout=20.0, check=False)
        req_img = hashlib.sha256(r.stdout.encode("utf-8")).hexdigest() if r.returncode == 0 else ""
        if req_local and req_local == req_img:
            _run(["docker", "tag", base, PREVIEW_IMAGE], timeout=15.0)
            state["backend_deps_sig"] = sig
            return PREVIEW_IMAGE

    _run(["docker", "build", "-q", "-t", PREVIEW_IMAGE, str(backend_dir)], timeout=600.0)
    state["backend_deps_sig"] = sig
    return PREVIEW_IMAGE


def _ensure_network() -> None:
    r = _run(["docker", "network", "inspect", DOCKER_NETWORK], timeout=10.0, check=False)
    if r.returncode != 0:
        _run(["docker", "network", "create", DOCKER_NETWORK], timeout=15.0)


def _container_running(name: str) -> bool:
    r = _run(["docker", "inspect", "-f", "{{.State.Running}}", name], timeout=10.0, check=False)
    return r.returncode == 0 and r.stdout.strip().lower() == "true"


def _ensure_preview_db(db_pass: str) -> None:
    _ensure_network()
    if _container_running(DB_CONTAINER):
        return
    _run(["docker", "rm", "-f", DB_CONTAINER], timeout=15.0, check=False)
    pg_img = _first_existing_image(POSTGRES_IMAGES)
    _run(
        [
            "docker", "run", "-d",
            "--name", DB_CONTAINER,
            "--network", DOCKER_NETWORK,
            "--restart", "unless-stopped",
            "-e", "POSTGRES_USER=postgres",
            "-e", f"POSTGRES_PASSWORD={db_pass}",
            "-e", "POSTGRES_DB=madaniyat_preview",
            "-e", "TZ=Asia/Tashkent",
            "-v", f"{DB_VOLUME}:/var/lib/postgresql/data",
            pg_img,
        ],
        timeout=60.0,
    )
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        r = _run(["docker", "exec", DB_CONTAINER, "pg_isready", "-U", "postgres", "-d", "madaniyat_preview"], timeout=5.0, check=False)
        if r.returncode == 0:
            return
        time.sleep(0.5)
    raise RuntimeError("Preview Postgres container failed to become ready")


def _ensure_secrets(state: dict) -> dict:
    changed = False
    defaults = {
        "db_password": lambda: secrets.token_hex(16),
        "secret_key": lambda: secrets.token_hex(32),
        "admin_secret_key": lambda: secrets.token_hex(32),
        "service_token": lambda: secrets.token_hex(24),
        "login_user": lambda: "preview_admin",
        "login_password": lambda: secrets.token_urlsafe(12),
    }
    for k, gen in defaults.items():
        if not state.get(k):
            state[k] = gen()
            changed = True
    if changed:
        _write_state(state)
    return state


def _stop_frontend() -> None:
    if shutil.which("systemctl"):
        _run(["systemctl", "--user", "disable", "--now", FRONTEND_UNIT], timeout=15.0, check=False)
    _run(["docker", "rm", "-f", FRONTEND_CONTAINER], timeout=15.0, check=False)


def _stop_backend(remove_volume: bool = False) -> None:
    _run(["docker", "rm", "-f", BACKEND_CONTAINER], timeout=20.0, check=False)
    if remove_volume:
        _run(["docker", "rm", "-f", DB_CONTAINER], timeout=20.0, check=False)
        _run(["docker", "volume", "rm", DB_VOLUME, MEDIA_VOLUME], timeout=20.0, check=False)


def _ensure_node_modules(frontend_dir: Path) -> None:
    nm_path = frontend_dir / "node_modules"
    express_dir = nm_path / "express"
    lock_file = frontend_dir / "package-lock.json"
    installed_lock = nm_path / ".package-lock.json"
    stale = lock_file.is_file() and (not installed_lock.is_file() or lock_file.stat().st_mtime > installed_lock.stat().st_mtime)
    if express_dir.is_dir() and not stale:
        return
    if nm_path.is_symlink():
        nm_path.unlink()
    if shutil.which("npm"):
        _run(["npm", "ci", "--omit=dev"], cwd=frontend_dir, timeout=180.0)
    else:
        user_flags = ["-u", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []
        _run(
            [
                "docker", "run", "--rm", "-m", "256m",
                *user_flags,
                "-e", "HOME=/tmp",
                "-v", f"{frontend_dir}:/portal", "-w", "/portal",
                "node:22-alpine", "npm", "ci", "--omit=dev",
            ],
            timeout=180.0,
        )


def _start_frontend(frontend_dir: Path, bind_ip: str, frontend_port: int, backend_port: int) -> str:
    _ensure_node_modules(frontend_dir)
    node_bin = shutil.which("node")
    has_systemd = bool(shutil.which("systemctl")) and _run(["systemctl", "--user", "status"], timeout=5.0, check=False).returncode in (0, 3)

    if node_bin and has_systemd:
        UNIT_DIR.mkdir(parents=True, exist_ok=True)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        unit_path = UNIT_DIR / FRONTEND_UNIT
        unit_path.write_text(
            "[Unit]\n"
            "Description=Jarvis Theater Preview Frontend\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f"WorkingDirectory={frontend_dir}\n"
            "Environment=NODE_ENV=production\n"
            f"Environment=HOST={bind_ip}\n"
            f"Environment=PORT={frontend_port}\n"
            "Environment=BACKEND_HOST=127.0.0.1\n"
            f"Environment=BACKEND_PORT={backend_port}\n"
            f"ExecStart={node_bin} server.js\n"
            "Restart=always\n"
            "RestartSec=2\n"
            f"StandardOutput=append:{LOG_DIR}/theater-preview-frontend.log\n"
            f"StandardError=append:{LOG_DIR}/theater-preview-frontend.log\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )
        _run(["systemctl", "--user", "daemon-reload"], timeout=15.0)
        _run(["systemctl", "--user", "restart", FRONTEND_UNIT], timeout=20.0)
        return "systemd"

    _run(["docker", "rm", "-f", FRONTEND_CONTAINER], timeout=15.0, check=False)
    docker_cmd = [
        "docker", "run", "-d",
        "--name", FRONTEND_CONTAINER,
        "--restart", "unless-stopped",
    ]
    if sys.platform == "darwin":
        docker_cmd += [
            "-p", f"{bind_ip}:{frontend_port}:{frontend_port}",
            "-e", "HOST=0.0.0.0",
            "-e", "BACKEND_HOST=host.docker.internal",
        ]
    else:
        docker_cmd += [
            "--network", "host",
            "-e", f"HOST={bind_ip}",
            "-e", "BACKEND_HOST=127.0.0.1",
        ]
    docker_cmd += [
        "-v", f"{frontend_dir}:/portal:ro",
    ]
    nm_path = frontend_dir / "node_modules"
    if nm_path.is_symlink():
        nm_target = nm_path.resolve()
        if nm_target.is_dir():
            docker_cmd += ["-v", f"{nm_target}:/portal/node_modules:ro"]
    docker_cmd += [
        "-w", "/portal",
        "-e", "NODE_ENV=production",
        "-e", f"PORT={frontend_port}",
        "-e", f"BACKEND_PORT={backend_port}",
        "node:22-alpine",
        "node", "server.js",
    ]
    _run(docker_cmd, timeout=60.0)
    return "docker"


def _seed_if_empty(state: dict, seed: bool) -> bool:
    _run(
        [
            "docker", "exec", BACKEND_CONTAINER,
            "python", "scripts/db/create_user.py", state["login_user"], state["login_password"],
        ],
        timeout=30.0,
    )
    if not seed:
        return False
    count_r = _run(
        [
            "docker", "exec", DB_CONTAINER,
            "psql", "-U", "postgres", "-d", "madaniyat_preview", "-tAc", "SELECT count(*) FROM theaters;",
        ],
        timeout=15.0,
        check=False,
    )
    try:
        count = int(count_r.stdout.strip() or "0")
    except ValueError:
        count = 0
    if count > 0:
        return False
    _run(["docker", "exec", BACKEND_CONTAINER, "python", "scripts/simulate/01_seed_venues.py"], timeout=60.0)
    _run(
        [
            "docker", "exec",
            "-e", f"SIM_SERVICE_TOKEN={state['service_token']}",
            "-e", "SIM_API_URL=http://127.0.0.1:8000",
            BACKEND_CONTAINER,
            "python", "scripts/simulate/02_stream_images.py", "--rounds", "1",
        ],
        timeout=60.0,
        check=False,
    )
    _run(
        [
            "docker", "exec",
            "-e", f"SIM_SERVICE_TOKEN={state['service_token']}",
            "-e", "SIM_API_URL=http://127.0.0.1:8000",
            BACKEND_CONTAINER,
            "python", "scripts/simulate/03_stream_detections.py", "--once",
        ],
        timeout=60.0,
        check=False,
    )
    return True


def _resolve_repo_dir(explicit: Path | None, default_dir: Path, slot: str, label: str) -> Path:
    if explicit is not None:
        p = explicit.expanduser().resolve()
        if not p.is_dir():
            raise FileNotFoundError(f"{label} directory not found: {p}")
        return p
    if default_dir.is_dir():
        return default_dir.resolve()
    repo_url = DEFAULT_REPO_URLS.get(slot)
    if repo_url:
        default_dir.parent.mkdir(parents=True, exist_ok=True)
        r = _run(
            ["git", "clone", repo_url, str(default_dir)],
            timeout=240.0,
            check=False,
            env=_git_auth_env(),
        )
        if r.returncode == 0 and default_dir.is_dir():
            return default_dir.resolve()
        raise FileNotFoundError(
            f"{label} directory not found: {default_dir} (auto-clone failed: {(r.stderr or r.stdout).strip()[:240]})"
        )
    raise FileNotFoundError(f"{label} directory not found: {default_dir}")


def start_preview(
    backend_dir: Path | None = None,
    frontend_dir: Path | None = None,
    backend_port: int | None = None,
    frontend_port: int | None = None,
    bind_ip: str | None = None,
    rebuild: bool = False,
    seed: bool = True,
) -> dict:
    bdir = _resolve_repo_dir(backend_dir, DEFAULT_BACKEND_DIR, "backend", "Backend")
    fdir = _resolve_repo_dir(frontend_dir, DEFAULT_FRONTEND_DIR, "frontend", "Frontend")

    preview_bdir, b_branch = _resolve_preview_checkout(bdir, "backend")
    preview_fdir, f_branch = _resolve_preview_checkout(fdir, "frontend")

    state = _ensure_secrets(_read_state())
    ip = (bind_ip or "").strip() or detect_tailscale_ip()
    mesh_dns = detect_tailscale_dns(ip)

    # Stop existing preview processes first so default ports (8427/8428) remain stable across updates.
    _stop_frontend()
    _run(["docker", "rm", "-f", BACKEND_CONTAINER], timeout=20.0, check=False)

    bport = allocate_port(BACKEND_PORT_RANGE, preferred=backend_port, hosts=("127.0.0.1",))
    fport = allocate_port(FRONTEND_PORT_RANGE, preferred=frontend_port, hosts=("127.0.0.1", ip), exclude={bport})

    image = _ensure_backend_image(preview_bdir, state, rebuild=rebuild)
    _ensure_preview_db(state["db_password"])

    preview_url = f"http://{ip}:{fport}"
    db_url = f"postgresql+asyncpg://postgres:{state['db_password']}@{DB_CONTAINER}:5432/madaniyat_preview"
    _run(
        [
            "docker", "run", "-d",
            "--name", BACKEND_CONTAINER,
            "--network", DOCKER_NETWORK,
            "--restart", "unless-stopped",
            "-p", f"127.0.0.1:{bport}:8000",
            "-v", f"{preview_bdir}:/app",
            "-v", f"{MEDIA_VOLUME}:/tmp/madaniyat_preview_media",
            "-e", f"DATABASE_URL={db_url}",
            "-e", "ROLE=",
            "-e", f"SECRET_KEY={state['secret_key']}",
            "-e", f"ADMIN_SECRET_KEY={state['admin_secret_key']}",
            "-e", "ADMIN_USER_MODEL=User",
            "-e", "ADMIN_USER_MODEL_USERNAME_FIELD=username",
            "-e", "TZ=Asia/Tashkent",
            "-e", "SFTPGO_MOUNT_PATH=/tmp/madaniyat_preview_media",
            "-e", "MEDIA_URL_PREFIX=/api/v1/media",
            "-e", f"PUBLIC_MEDIA_BASE_URL={preview_url}",
            "-e", "BACKEND_CORS_ORIGINS=",
            "-e", f"SERVICE_API_TOKENS={state['service_token']}",
            image,
            "sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000",
        ],
        timeout=60.0,
    )

    backend_url = f"http://127.0.0.1:{bport}"
    b_ok, b_code = _wait_http(f"{backend_url}/api/v1/health-check/", timeout=60.0)
    if not b_ok:
        logs = _run(["docker", "logs", "--tail", "40", BACKEND_CONTAINER], timeout=10.0, check=False)
        raise RuntimeError(f"Preview backend unhealthy on {backend_url} (HTTP {b_code}): {(logs.stdout + logs.stderr)[-600:]}")

    seeded = _seed_if_empty(state, seed=seed)
    frontend_mode = _start_frontend(preview_fdir, ip, fport, bport)

    f_ok, f_code = _wait_http(f"{preview_url}/", timeout=25.0)
    p_ok, p_code = _wait_http(f"{preview_url}/api/v1/health-check/", timeout=20.0)
    if not (f_ok and p_ok):
        raise RuntimeError(f"Preview frontend/proxy unhealthy on {preview_url} (html={f_code}, proxy={p_code})")

    state.update({
        "node": NODE_NAME,
        "tailscale_ip": ip,
        "tailscale_dns": mesh_dns,
        "url": preview_url,
        "mesh_url": f"http://{mesh_dns}:{fport}" if mesh_dns else "",
        "backend_url": backend_url,
        "backend_port": bport,
        "frontend_port": fport,
        "backend_dir": str(preview_bdir),
        "frontend_dir": str(preview_fdir),
        "backend_branch": b_branch,
        "backend_commit": _git_head(preview_bdir),
        "frontend_branch": f_branch,
        "frontend_commit": _git_head(preview_fdir),
        "frontend_mode": frontend_mode,
        "seeded": seeded,
        "updated_at": time.time(),
    })
    _write_state(state)
    return {
        "ok": True,
        "node": NODE_NAME,
        "tailscale_ip": ip,
        "url": preview_url,
        "mesh_url": state["mesh_url"],
        "backend_url": backend_url,
        "backend_port": bport,
        "frontend_port": fport,
        "backend_health": b_code,
        "frontend_health": f_code,
        "proxy_health": p_code,
        "backend_branch": state["backend_branch"],
        "backend_commit": state["backend_commit"],
        "frontend_branch": state["frontend_branch"],
        "frontend_commit": state["frontend_commit"],
        "frontend_mode": frontend_mode,
        "seeded": seeded,
        "login_user": state["login_user"],
        "login_password": state["login_password"],
    }


def status_preview() -> dict:
    state = _read_state()
    if not state.get("url"):
        return {"ok": True, "running": False, "node": NODE_NAME}
    b_ok, b_code, _ = _http_status(f"http://127.0.0.1:{state.get('backend_port', 8427)}/api/v1/health-check/")
    f_ok, f_code, _ = _http_status(f"{state['url']}/")
    p_ok, p_code, _ = _http_status(f"{state['url']}/api/v1/health-check/")
    return {
        "ok": True,
        "running": b_ok and f_ok and p_ok,
        "node": state.get("node", NODE_NAME),
        "url": state.get("url", ""),
        "mesh_url": state.get("mesh_url", ""),
        "backend_url": state.get("backend_url", ""),
        "backend_health": b_code,
        "frontend_health": f_code,
        "proxy_health": p_code,
        "backend_commit": state.get("backend_commit", ""),
        "frontend_commit": state.get("frontend_commit", ""),
        "login_user": state.get("login_user", ""),
    }


def stop_preview(remove_volume: bool = False) -> dict:
    _stop_frontend()
    _stop_backend(remove_volume=remove_volume)
    return {"ok": True, "stopped": True, "removed_volume": remove_volume, "node": NODE_NAME}


def _via_local_node_agent(action: str, payload: dict | None = None) -> dict | None:
    """When running inside a confined snap (no `docker` binary), delegate to local node_agent."""
    port = os.environ.get("JARVIS_NODE_PORT", "8780")
    token = os.environ.get("JARVIS_CLUSTER_TOKEN", "").strip()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps({"action": action, **(payload or {})}).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/theater/preview",
        data=body,
        headers=headers,
        method="POST",
    )
    timeout = 620.0 if action == "start" else 30.0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        if e.code == 404:
            return None
        raise RuntimeError(f"node_agent /theater/preview failed ({e.code}): {raw[:300]}") from e
    except OSError:
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="action", required=True)

    p_start = sub.add_parser("start", help="Start or refresh the isolated Theater Tailscale preview")
    p_start.add_argument("--backend-dir", type=Path, default=None)
    p_start.add_argument("--frontend-dir", type=Path, default=None)
    p_start.add_argument("--backend-port", type=int, default=None)
    p_start.add_argument("--frontend-port", type=int, default=None)
    p_start.add_argument("--bind", default=None, help="Bind IP for frontend (defaults to Tailscale IPv4)")
    p_start.add_argument("--rebuild", action="store_true", help="Force rebuild preview backend Docker image")
    p_start.add_argument("--no-seed", action="store_true", help="Skip seeding simulated venues when DB is empty")

    p_stop = sub.add_parser("stop", help="Stop the Theater Tailscale preview")
    p_stop.add_argument("--remove-volume", action="store_true", help="Also delete preview Postgres & media volumes")

    sub.add_parser("status", help="Show Theater Tailscale preview status and health")

    args = ap.parse_args()
    if not shutil.which("docker"):
        payload: dict = {}
        if args.action == "start":
            payload = {
                "backend_dir": str(args.backend_dir) if args.backend_dir else None,
                "frontend_dir": str(args.frontend_dir) if args.frontend_dir else None,
                "backend_port": args.backend_port,
                "frontend_port": args.frontend_port,
                "bind_ip": args.bind,
                "rebuild": args.rebuild,
                "seed": not args.no_seed,
            }
        elif args.action == "stop":
            payload = {"remove_volume": args.remove_volume}
        delegated = _via_local_node_agent(args.action, payload)
        if delegated is not None:
            print(json.dumps(delegated, indent=2))
            return 0 if delegated.get("ok", True) else 1

    if args.action == "start":
        res = start_preview(
            backend_dir=args.backend_dir,
            frontend_dir=args.frontend_dir,
            backend_port=args.backend_port,
            frontend_port=args.frontend_port,
            bind_ip=args.bind,
            rebuild=args.rebuild,
            seed=not args.no_seed,
        )
        print(json.dumps(res, indent=2))
        return 0
    if args.action == "stop":
        print(json.dumps(stop_preview(remove_volume=args.remove_volume), indent=2))
        return 0
    if args.action == "status":
        print(json.dumps(status_preview(), indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
