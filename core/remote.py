"""Remote build, workspace sync, and continuous hosting client for Andijon / Namangan.

Uses `https://node-<host>.sanjarbek17.uz` first and falls back automatically to
`ssh <host> ... scripts/node_agent.py --rpc` when HTTPS is unreachable or times out.
"""
import asyncio
import base64
import contextlib
import json
import logging
import os
import shlex
import subprocess
import time
from pathlib import Path

import httpx

from . import cluster, config, filesync, maclink
from .config import DEV, HERE, REMOTE_HOSTS, node_ssh_host, project_stopped, remote_hosts
from .paths import under_tests

log = logging.getLogger("jarvis.remote")

REMOTE_JARVIS_DIR = "~/dev/side_project/projects/jarvis"
ORIGIN_CERT = Path.home() / ".cloudflared" / "cert-sanjarbek17.pem"
TUNNEL_IDS = {
    "andijon": "6557231f-46fa-4cd6-a1c5-899ff42f3160",
    "namangan": "7c8d255b-0af6-4e19-b061-b338c06597cb",
}
_SSH_OPTS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=15")


def _hosts() -> tuple[str, ...]:
    return REMOTE_HOSTS if REMOTE_HOSTS != config.REMOTE_HOSTS else remote_hosts()


def _tunnel_id(host: str) -> str:
    return str(config.node_info(host).get("tunnel_id") or TUNNEL_IDS.get(host.lower()) or "").strip()
NODE_STATUS_TTL = 30.0
_node_status: dict[str, tuple[float, bool]] = {}


def mark_node_offline(host: str) -> None:
    """Remember that `host` just failed a remote call so the runner falls back immediately."""
    h = (host or "").strip().lower()
    if h in _hosts():
        _node_status[h] = (time.monotonic(), False)


def _node_url(host: str) -> str:
    return cluster.node_urls().get(host.lower(), "")


async def _ssh_rpc(host: str, method: str, path: str, payload: dict | None = None, timeout: float = 30.0) -> dict:
    ssh_host = node_ssh_host(host)
    cmd_remote = f"cd {REMOTE_JARVIS_DIR} && .venv/bin/python scripts/node_agent.py --rpc {shlex.quote(method)} {shlex.quote(path)}"
    # Our own node: run the agent here. SSHing to ourselves needs our own host key in known_hosts, which
    # nobody ever adds, so it failed with "Host key verification failed" (ticket 261d680e).
    argv = (("bash", "-c", cmd_remote.replace(REMOTE_JARVIS_DIR, shlex.quote(str(config.HERE)), 1))
            if host.strip().lower() == config.NODE_NAME and not under_tests() else ("ssh", *_SSH_OPTS, ssh_host, cmd_remote))
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    body = json.dumps(payload).encode() if payload is not None else b""
    try:
        out, err = await asyncio.wait_for(proc.communicate(body), timeout=timeout)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        raise TimeoutError(f"SSH RPC {method} {path} to {host} timed out after {timeout}s")
    if proc.returncode != 0:
        msg = err.decode(errors="replace").strip() or out.decode(errors="replace").strip()
        raise RuntimeError(f"SSH RPC {method} {path} on {host} failed ({proc.returncode}): {msg[:300]}")
    text = out.decode(errors="replace").strip()
    if not text:
        return {"ok": False, "error": "empty SSH RPC response"}
    return json.loads(text.splitlines()[-1])


async def _mac_rpc(method: str, path: str, payload: dict | None, timeout: float) -> dict:
    """The Mac has no node agent of its own to reach: its standby Jarvis runs the same request
    (`node_agent.py --rpc`) for us through the Mac link (ticket 757ea014). Raises when the Mac can't be reached,
    like an unreachable server, so a worker being followed isn't taken for finished."""
    res = await maclink.call("rpc", timeout=timeout + 30, method=method.upper(), path=path, payload=payload)
    if not res.get("ok"):
        raise RuntimeError(f"Mac link {method} {path}: {res.get('error')}")
    return res.get("result") or {}


async def node_available(host: str, fresh: bool = False) -> bool:
    """True when `host` is reachable to run a worker (cached briefly so runner ticks stay cheap)."""
    h = (host or "").strip().lower()
    if not h:
        return False
    if h == config.NODE_NAME:
        return True
    if h == "mac":
        return True if config.IS_MAC else await maclink.available(fresh=fresh)
    if h not in _hosts():
        return False
    if under_tests():
        return True
    if not fresh and (cached := _node_status.get(h)) and time.monotonic() - cached[0] < NODE_STATUS_TTL:
        return cached[1]
    ok = False
    url = _node_url(h)
    if url:
        with contextlib.suppress(Exception):
            async with httpx.AsyncClient() as client:
                r = await client.get(f"{url}/health", timeout=5.0)
                if r.status_code == 200 and (r.json() or {}).get("ok"):
                    ok = True
    if not ok:
        with contextlib.suppress(Exception):
            res = await _ssh_rpc(h, "GET", "/health", None, timeout=8.0)
            ok = bool(res.get("ok"))
    _node_status[h] = (time.monotonic(), ok)
    return ok


async def call_node(host: str, method: str, path: str, payload: dict | None = None, timeout: float = 20.0) -> dict:
    """Invoke a Node Agent endpoint via HTTPS first, falling back to SSH RPC."""
    if host == "mac":
        return await _mac_rpc(method, path, payload, timeout)
    url = _node_url(host)
    headers = cluster.auth_headers()
    if url and headers:
        try:
            async with httpx.AsyncClient() as client:
                if method.upper() == "GET":
                    r = await client.get(f"{url}{path}", headers=headers, timeout=timeout)
                else:
                    r = await client.post(f"{url}{path}", json=payload or {}, headers=headers, timeout=timeout)
                if r.status_code < 500 and r.status_code != 401:
                    return r.json()
                log.warning("HTTPS %s %s on %s returned HTTP %s; falling back to SSH", method, path, host, r.status_code)
        except Exception as e:
            log.warning("HTTPS %s %s on %s failed (%s); falling back to SSH", method, path, host, type(e).__name__)
    return await _ssh_rpc(host, method.upper(), path, payload, timeout=max(timeout, 30.0))


async def call_node_bytes(host: str, path: str, timeout: float = 25.0) -> bytes | None:
    """Fetch binary content (e.g. screenshot PNG) over HTTPS with SSH RPC base64 fallback."""
    if host == "mac":
        res = await _mac_rpc("GET", path, None, timeout)
        return base64.b64decode(res["b64"]) if res.get("ok") and res.get("b64") else None
    url = _node_url(host)
    headers = cluster.auth_headers()
    if url and headers:
        try:
            async with httpx.AsyncClient() as client:
                r = await client.get(f"{url}{path}", headers=headers, timeout=timeout)
                if r.status_code == 200:
                    return r.content
                if r.status_code == 404:
                    return None
        except Exception as e:
            log.warning("HTTPS GET %s on %s failed (%s); falling back to SSH", path, host, type(e).__name__)
    res = await _ssh_rpc(host, "GET", path, None, timeout=max(timeout, 30.0))
    if res.get("ok") and res.get("b64"):
        return base64.b64decode(res["b64"])
    return None


class LocalOnlyRepoError(RuntimeError):
    """A project folder is a git checkout with no origin: it can't be cloned on another node and must never be mirrored."""


def local_only_repos(rel_folders: list[str]) -> list[str]:
    """Folders that are git checkouts without an `origin` remote (ticket ce35f75e). discover_project_repos used to class
    them as non-git, so the sender mirrored a stub over the node's real checkout (or, after the guard, skipped them silently)."""
    out: list[str] = []
    for rel in rel_folders:
        fp = (DEV / rel).resolve()
        if filesync.is_git_checkout(fp):
            r = subprocess.run(["git", "-C", str(fp), "remote", "get-url", "origin"], capture_output=True, text=True, timeout=15)
            if r.returncode != 0 or not r.stdout.strip():
                out.append(rel)
    return out


def discover_project_repos(rel_folders: list[str]) -> tuple[dict[str, str], list[str]]:
    """Return (origin_urls_by_folder, non_git_folders) inspecting Mac ~/dev. Git checkouts without an origin are in
    neither (see local_only_repos): they are not plain folders."""
    origins: dict[str, str] = {}
    non_git: list[str] = []
    for rel in rel_folders:
        fp = (DEV / rel).resolve()
        if filesync.is_git_checkout(fp):
            r = subprocess.run(
                ["git", "-C", str(fp), "remote", "get-url", "origin"],
                capture_output=True, text=True, timeout=15,
            )
            if r.returncode == 0 and r.stdout.strip():
                origins[rel] = r.stdout.strip()
                continue
        if fp.exists() and not filesync.is_git_checkout(fp):
            non_git.append(rel)
    return origins, non_git


async def sync_env_files(host: str, rel_folders: list[str]) -> list[str]:
    """Copy local untracked .env* files (excluding .env.example) to the same folders on `host` (mode 600), through
    its node agent: the fleet's SSH policy doesn't let every node SSH to every other one (ticket 470a5b11)."""
    synced: list[str] = []
    for rel in rel_folders:
        local_dir = (DEV / rel).resolve()
        if await asyncio.to_thread(filesync.is_same_repo, local_dir, HERE):
            # Jarvis's own .env holds host-specific JARVIS_NODE_NAME / JARVIS_SESSION_NAME.
            continue
        if not filesync.env_files(local_dir):
            continue
        try:
            packed = await asyncio.to_thread(filesync.pack_env, local_dir)
            res = await call_node(host, "POST", "/workers/files/put", {"rel": rel, "mode": "env", "tar_b64": packed},
                                  timeout=60.0)
        except Exception as e:
            res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        if res.get("ok"):
            synced += [f"{rel}/{name}" for name in res.get("written") or []]
        else:
            log.warning("failed syncing %s/.env files to %s: %s", rel, host, str(res.get("error"))[:200])
    return synced


async def sync_to_remote(host: str, rel_folders: list[str]) -> tuple[dict[str, str], list[str]]:
    """Ensure repos & non-origin folders + .env secrets exist on target server."""
    if host == "mac":
        return {}, []          # a Mac project's own folders, .env files and checkouts are on the Mac already
    local_only = await asyncio.to_thread(local_only_repos, rel_folders)
    if local_only:
        raise LocalOnlyRepoError(
            f"{', '.join(local_only)} is a git repo with no origin on this node, so {host} can't clone it and must not be "
            "overwritten with a copy: add an origin (push it to GitHub) or pin the project to the node that holds it")
    origins, non_git = await asyncio.to_thread(discover_project_repos, rel_folders)
    for rel in non_git:
        local_dir = (DEV / rel).resolve()
        if local_dir.is_dir():
            packed = await asyncio.to_thread(filesync.pack_tree, local_dir)
            res = await call_node(host, "POST", "/workers/files/put", {"rel": rel, "mode": "tree", "tar_b64": packed},
                                  timeout=120.0)
            if not res.get("ok"):
                raise RuntimeError(f"copying {rel} to {host} failed: {res.get('error')}")
    await sync_env_files(host, rel_folders)
    return origins, non_git


async def sync_from_remote(host: str, rel_folders: list[str], origins: dict[str, str], non_git: list[str]) -> None:
    """Keep Mac checkout up to date cleanly after a remote worker finishes (no heavy builds)."""
    if host == "mac":
        return                 # the work stays on the Mac, where it was done
    for rel in origins:
        local_dir = (DEV / rel).resolve()
        if (local_dir / ".git").exists():
            def _ff_pull(p=local_dir):
                st = subprocess.run(["git", "-C", str(p), "status", "--porcelain"], capture_output=True, text=True, timeout=15)
                if st.returncode == 0 and not st.stdout.strip():
                    subprocess.run(["git", "-C", str(p), "fetch", "--prune", "origin"], capture_output=True, text=True, timeout=60)
                    subprocess.run(["git", "-C", str(p), "merge", "--ff-only", "origin/dev"], capture_output=True, text=True, timeout=30)
            with contextlib.suppress(Exception):
                await asyncio.to_thread(_ff_pull)
    for rel in non_git:
        local_dir = (DEV / rel).resolve()
        if local_dir.is_dir() and not filesync.is_git_checkout(local_dir):   # never mirror over a git checkout
            try:
                res = await call_node(host, "POST", "/workers/files/get", {"rel": rel}, timeout=120.0)
                if not res.get("ok"):
                    raise RuntimeError(res.get("error"))
                await asyncio.to_thread(filesync.mirror_tree, local_dir, str(res.get("tar_b64") or ""))
            except Exception as e:
                log.warning("couldn't copy %s back from %s: %s", rel, host, e)


async def prepare_remote_work(
    host: str, project: str, ref: str, rel_folders: list[str], origins: dict[str, str], parallel: bool
) -> dict:
    return await call_node(
        host,
        "POST",
        "/workers/prepare",
        {"project": project, "ref": ref, "folders": rel_folders, "origin_urls": origins, "parallel": parallel},
        timeout=90.0,
    )


async def can_parallel(host: str, rel_folders: list[str]) -> tuple[bool, str]:
    """Whether the project's main folder is a git repo on `host` (so a second worker can have a worktree there)."""
    res = await call_node(host, "POST", "/workers/can_parallel", {"folders": rel_folders}, timeout=20.0)
    return bool(res.get("ok") and res.get("parallel")), str(res.get("why") or res.get("error") or "")


async def start_remote_worker(host: str, payload: dict) -> dict:
    return await call_node(host, "POST", "/workers/start", payload, timeout=30.0)


async def poll_remote_worker(host: str, ref: str, offset: int) -> dict:
    return await call_node(host, "GET", f"/workers/status/{ref}?offset={offset}", None, timeout=20.0)


async def stop_remote_worker(host: str, ref: str, remove_worktrees: bool = True, pid: int = 0, park: bool = False) -> dict:
    """`pid`: only that worker, not a newer one of the same ticket (0 = whichever the node has)."""
    return await call_node(host, "POST", f"/workers/stop/{ref}",
                           {"remove_worktrees": remove_worktrees, "pid": pid, "park": park}, timeout=30.0)


async def cleanup_remote_worker(host: str, ref: str, remove_worktrees: bool = True, pid: int = 0, park: bool = False) -> dict:
    return await call_node(host, "POST", f"/workers/cleanup/{ref}",
                           {"remove_worktrees": remove_worktrees, "pid": pid, "park": park}, timeout=30.0)


async def download_remote_shots(host: str, ref: str, shot_names: list[str], local_dir: Path) -> list[Path]:
    local_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    for name in shot_names:
        dst = local_dir / name
        if not dst.exists():
            raw = await call_node_bytes(host, f"/workers/shot/{ref}/{name}")
            if raw:
                dst.write_bytes(raw)
        if dst.exists():
            saved.append(dst)
    return saved


def ensure_preview_dns(host: str, domain: str) -> bool:
    """Create/update Cloudflare DNS CNAME for a hosted preview domain pointing to `host`'s tunnel."""
    tid = _tunnel_id(host)
    if not tid or not ORIGIN_CERT.exists():
        return False
    cloudflared = os.environ.get("CLOUDFLARED_BIN") or "/opt/homebrew/bin/cloudflared"
    if not Path(cloudflared).exists():
        cloudflared = "cloudflared"
    try:
        r = subprocess.run(
            [cloudflared, "--origincert", str(ORIGIN_CERT), "tunnel", "route", "dns", "--overwrite-dns", tid, domain],
            capture_output=True, text=True, timeout=30,
        )
        return r.returncode == 0
    except Exception as e:
        log.warning("DNS route failed for %s -> %s: %s", domain, host, e)
        return False


async def sync_hosted_dns(host: str) -> list[dict]:
    """Fetch hosted services from `host` and ensure Cloudflare DNS CNAMEs exist when on Mac."""
    if host not in _hosts():
        return []
    res = await call_node(host, "GET", "/services/list", None, timeout=15.0)
    services = res.get("services") or []
    for svc in services:
        if svc.get("domain") and svc.get("active"):
            await asyncio.to_thread(ensure_preview_dns, host, svc["domain"])
    return services


async def stop_project_services(project: str) -> list[str]:
    """Stop any active hosted services belonging to a stopped project across remote servers."""
    want = project.strip().lower()
    if not want:
        return []
    stopped: list[str] = []
    for h in _hosts():
        try:
            res = await call_node(h, "GET", "/services/list", None, timeout=10.0)
        except Exception as e:
            log.warning("couldn't list hosted services on %s while stopping %s: %s", h, project, e)
            continue
        for svc in res.get("services") or []:
            if not svc.get("active"):
                continue
            svc_proj = str(svc.get("project") or "").strip().lower()
            if svc_proj == want and svc.get("slug"):
                try:
                    await call_node(h, "POST", "/services/stop", {"slug": svc["slug"], "remove": False}, timeout=15.0)
                    stopped.append(f"{h}:{svc['slug']}")
                except Exception as e:
                    log.warning("couldn't stop hosted service %s on %s: %s", svc["slug"], h, e)
    return stopped


async def manage_hosted_services(
    server: str = "",
    action: str = "list",
    slug: str = "",
    cwd: str = "",
    cmd: str = "",
    port: int | None = None,
    health_path: str = "/health",
    continuous: bool = True,
    description: str = "",
    project: str = "",
    public: bool = False,
) -> str:
    """List, start, or stop continuous/preview hosted services on remote servers."""
    act = (action or "list").strip().lower()
    hosts = _hosts()
    targets = [server.strip().lower()] if server.strip() else list(hosts)
    targets = [t for t in targets if t in hosts]
    if not targets:
        return f"Unknown server {server!r}. Choose one of: {', '.join(hosts)}."

    if act == "list":
        lines: list[str] = []
        for h in targets:
            try:
                services = await sync_hosted_dns(h)
                if not services:
                    lines.append(f"- {h}: no hosted services configured.")
                    continue
                for s in services:
                    state = "🟢 active" if s.get("active") else "⚪ stopped"
                    health = "healthy" if s.get("healthy") else "unhealthy"
                    if s.get("active") and s.get("local_healthy") and not s.get("healthy"):
                        health = "NOT OPENABLE: " + str((s.get("public") or {}).get("reason") or "public link fails")
                    mode = "continuous" if s.get("continuous", True) else "preview"
                    lines.append(
                        f"- {h} `{s.get('slug')}` ({mode}): {s.get('url')} -> :{s.get('port')} "
                        f"[{state}, {health}]"
                        + (f" — {s.get('description')}" if s.get("description") else "")
                    )
            except Exception as e:
                lines.append(f"- {h}: unreachable ({e})")
        return "\n".join(lines) if lines else "No hosted services found."

    if len(targets) != 1 or not slug.strip():
        return f"Specify both `server` ({', '.join(hosts)}) and `service` slug."
    host = targets[0]

    if act == "stop":
        res = await call_node(host, "POST", "/services/stop", {"slug": slug.strip(), "remove": False}, timeout=20.0)
        return f"Stopped `{res.get('slug', slug)}` on {host}."

    if act == "start":
        if project.strip() and (why := project_stopped(project.strip())):
            return f"{project.strip()} is stopped ({why}). Resume it before starting services."
        if not cwd.strip() or not cmd.strip():
            return "Starting a service requires `cwd` and `cmd`."
        res = await call_node(
            host,
            "POST",
            "/services/start",
            {
                "slug": slug.strip(),
                "cwd": cwd.strip(),
                "cmd": cmd.strip(),
                "port": port,
                "health_path": health_path,
                "continuous": continuous,
                "description": description,
                "project": project.strip(),
                "public": public,
            },
            timeout=40.0,
        )
        svc = res.get("service") or {}
        if svc.get("domain"):
            await asyncio.to_thread(ensure_preview_dns, host, svc["domain"])
        return (
            f"Hosted `{svc.get('slug')}` on {host}: {svc.get('url')} (:{svc.get('port')}, "
            f"active={svc.get('active')}, healthy={svc.get('healthy')})"
            + (f" WARNING: {svc['problem']}" if svc.get("problem") else "")
        )

    return f"Unknown action {action!r}. Use 'list', 'start', or 'stop'."
