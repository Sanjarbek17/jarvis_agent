"""Always-on Node Agent + 3-tier failover supervisor for Andijon / Namangan (order: cluster.tier_order()).

Runs on 127.0.0.1:8780 behind Cloudflare Tunnel (`node-<name>.sanjarbek17.uz`),
independent of the standby `jarvis.service` daemon:
  - `GET  /health`                 unauthenticated node liveness check
  - `GET  /status`                 authenticated host/service telemetry
  - `POST /ask`                    read-only AI Q&A over live node state (used by `ask_server` tool)
  - `GET  /cluster/status`         current lease & jarvis daemon state
  - `POST /cluster/heartbeat`      receive active node heartbeat (detects split-brain via need_yield)
  - `POST /cluster/sync`           receive a whole var/ state archive (from a holder on older code)
  - `POST /cluster/sync/plan`      the holder's state as piece ids: answers the missing ones, or applies it
  - `POST /cluster/sync/blocks`    receive missing pieces of the state
  - `POST /cluster/yield`          stop local Jarvis cleanly & checkpoint SQLite for failback
  - `GET  /cluster/state`          export local var/ state archive for returning higher-tier node
  - `GET  /cluster/files/manifest` bucket file inventory (app_files, app_images, inbox, expense_files)
  - `POST /cluster/files/upload`   receive bucket tar.gz chunk
  - `POST /cluster/files/pull`     stream requested bucket files back to recovering node

Also runs a background failover supervisor that promotes this host when all higher-priority
tiers have missed their leases and internet is confirmed reachable.
"""
import asyncio
import base64
import contextlib
import fcntl
import gzip
import json
import logging
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from dotenv import load_dotenv
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
import uvicorn

HERE = Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from core.paths import ROOT  # noqa: E402  (a worktree has no .env: use the main checkout's)
load_dotenv(ROOT / ".env")

from core import accounts, appserver, claudecli, cluster, codewatch, filesync, folderlinks, gitsync, hands, logmask, maclink, outbox, parkwork, procid, relay, state_sync, workerscope  # noqa: E402
from core.config import AGY_WORKER_MODEL, DEV, LOGS, NODE_NAME, SESSION, SHOTS, STATE  # noqa: E402
from scripts import host_service, theater_preview  # noqa: E402

REMOTE_WORKERS = STATE / "remote_workers.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(message)s",
)
log = logging.getLogger("jarvis.node_agent")

PORT = int(os.environ.get("JARVIS_NODE_PORT", "8780"))
HOST = os.environ.get("JARVIS_NODE_HOST", "127.0.0.1")
BOOT_GRACE = int(os.environ.get("JARVIS_BOOT_GRACE", "90"))
NAMANGAN_EXTRA_WAIT = int(os.environ.get("JARVIS_TIER3_EXTRA_WAIT", "45"))
FAILBACK_DELAY = int(os.environ.get("JARVIS_FAILBACK_DELAY", "300"))
SUPERVISOR_TICK = 10
ISOLATED_MIN_PEERS = 3               # this many peers silent at once means we are the one that's cut off
GRACEFUL_SHUTDOWN_TIMEOUT = int(os.environ.get("JARVIS_NODE_SHUTDOWN_TIMEOUT", "5"))
JARVIS_HEALTH_URL = f"http://127.0.0.1:{os.environ.get('JARVIS_APP_PORT', '8790')}/api/health"

ASK_SYSTEM = """You are the read-only Node Agent running on the {node} Ubuntu server.
Answer Sanjar's question concisely based ONLY on the telemetry snapshot below and read-only shell inspection if needed.
STRICT RULES:
- Read-only only: you may inspect processes, logs, disk, memory, GPU, Docker containers, systemd units, or file sizes.
- NEVER modify files, restart/stop services, edit databases, or run destructive commands.
- NEVER output secrets, tokens, passwords, private keys, or .env file contents.
"""


def _run_cmd(cmd: list[str], timeout: float = 8.0) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        out = (r.stdout or r.stderr or "").strip()
        return r.returncode, out
    except Exception as e:
        return 1, str(e)


async def _run_cmd_async(cmd: list[str], timeout: float = 8.0) -> tuple[int, str]:
    return await asyncio.to_thread(_run_cmd, cmd, timeout)


def _systemctl_active(unit: str, user: bool = True) -> bool:
    cmd = ["systemctl", "--user", "is-active", unit] if user else ["systemctl", "is-active", unit]
    rc, out = _run_cmd(cmd, timeout=4.0)
    return rc == 0 and out.strip() == "active"


def _local_session_exists() -> bool:
    return Path(f"{SESSION}.session").is_file()


def _local_jarvis_running() -> bool:
    if _systemctl_active("jarvis.service", user=True):
        return True
    # Fallback port probe in case jarvis.py was launched manually outside systemd
    with contextlib.suppress(OSError):
        with socket.create_connection(("127.0.0.1", int(os.environ.get("JARVIS_APP_PORT", "8790"))), timeout=0.6):
            return True
    return False


def _stop_local_jarvis() -> None:
    if _systemctl_active("jarvis.service", user=True):
        _run_cmd(["systemctl", "--user", "stop", "jarvis.service"], timeout=25.0)
    # Terminate any orphaned local workers started by this host so none mutate repos after yield
    workers_file = STATE / "workers.json"
    if workers_file.exists():
        with contextlib.suppress(Exception):
            data = json.loads(workers_file.read_text())
            for w in data.get("workers", []):
                if (w.get("host") or NODE_NAME) == NODE_NAME and (pid := w.get("pid")):
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(int(pid), 15)
    # Checkpoint SQLite WAL cleanly before shipping boards.db back
    boards_db = STATE / "boards.db"
    if boards_db.exists():
        with contextlib.suppress(Exception):
            con = sqlite3.connect(boards_db, timeout=5.0)
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            con.close()


def _start_local_jarvis() -> bool:
    rc, out = _run_cmd(["systemctl", "--user", "start", "jarvis.service"], timeout=20.0)
    if rc != 0:
        log.error("failed to start jarvis.service: %s", out)
        return False
    # Ensure app tunnel daemon is running so jarvis.sanjarbek17.uz connects once :8790 is up
    _run_cmd(["systemctl", "--user", "start", "jarvis-app-tunnel.service"], timeout=10.0)
    return True


async def collect_telemetry() -> dict:
    """Gather lightweight system, GPU, Docker, and Jarvis service status in parallel."""
    (uptime_rc, uptime_out), (df_rc, df_out), (free_rc, free_out), (gpu_rc, gpu_out), (docker_rc, docker_out) = (
        await asyncio.gather(
            _run_cmd_async(["uptime", "-p"]),
            _run_cmd_async(["df", "-h", "/", "/mnt/hdd"] if Path("/mnt/hdd").exists() else ["df", "-h", "/"]),
            _run_cmd_async(["free", "-h"]),
            _run_cmd_async(
                ["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                 "--format=csv,noheader,nounits"]
            ),
            _run_cmd_async(["docker", "ps", "--format", "table {{.Names}}\t{{.Status}}\t{{.Ports}}"]),
        )
    )
    workers_summary = []
    workers_file = STATE / "workers.json"
    if workers_file.exists():
        with contextlib.suppress(Exception):
            workers_summary = json.loads(workers_file.read_text()).get("workers", [])

    return {
        "node": NODE_NAME,
        "tier": cluster.tier_of(),
        "time": time.strftime("%Y-%m-%d %H:%M:%S %z"),
        "uptime": uptime_out if uptime_rc == 0 else "unknown",
        "memory": free_out if free_rc == 0 else "unavailable",
        "disk": df_out if df_rc == 0 else "unavailable",
        "gpu": gpu_out if gpu_rc == 0 else "none/unavailable",
        "docker": docker_out if docker_rc == 0 else "docker unavailable",
        "services": {
            "jarvis": _systemctl_active("jarvis.service", user=True),
            "jarvis_node": _systemctl_active("jarvis-node.service", user=True),
            "jarvis_app_tunnel": _systemctl_active("jarvis-app-tunnel.service", user=True),
            "cloudflared": _systemctl_active("cloudflared.service", user=False),
        },
        "workers": workers_summary,
        "lease": cluster.load_lease(),
    }


def _find_cli_binary() -> tuple[str, str]:
    """Return ('agy'|'claude', path) for the local CLI runner."""
    for name, candidates in (
        ("agy", [shutil.which("agy"), str(Path.home() / ".local/bin/agy"), "/opt/homebrew/bin/agy"]),
        ("claude", [shutil.which("claude"), str(Path.home() / ".local/bin/claude"), "/opt/homebrew/bin/claude"]),
    ):
        for c in candidates:
            if c and Path(c).is_file():
                return name, c
    return "", ""


def _parse_cli_output(kind: str, raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    if text.startswith("{"):
        with contextlib.suppress(json.JSONDecodeError):
            data = json.loads(text)
            for key in ("content", "result", "text", "response"):
                if isinstance(data.get(key), str) and data[key].strip():
                    return data[key].strip()
    return text


ASK_TIMEOUT = float(os.environ.get("JARVIS_NODE_ASK_TIMEOUT", "75.0"))


def _is_cli_error(kind: str, rc: int, raw: str) -> bool:
    if rc != 0:
        return True
    text = raw.strip()
    if text.startswith("{"):
        with contextlib.suppress(json.JSONDecodeError):
            data = json.loads(text)
            if data.get("status") == "ERROR" or data.get("is_error"):
                return True
    return False


def _build_ask_cmd(kind: str, binary: str, prompt: str) -> list[str]:
    if kind == "agy":
        return [
            binary, "-p", prompt,
            "--output-format", "json",
            "--dangerously-skip-permissions",
            "--print-timeout", f"{max(10, int(ASK_TIMEOUT) - 5)}s",
            "--model", os.environ.get("JARVIS_NODE_ASK_MODEL", "gemini-4-hydrogen-high"),
        ]
    return [binary, "-p", prompt, "--output-format", "json", "--permission-mode", "bypassPermissions"]


async def answer_question(question: str) -> dict:
    """Answer a read-only question about this server using telemetry + local CLI brain."""
    log.info("/ask question on %s: %s", NODE_NAME, question.strip()[:120])
    telemetry = await collect_telemetry()
    if accounts.active_engine() == "claude" and (claude_bin := accounts.claude_cli()):
        kind, binary = "claude", claude_bin
    else:
        kind, binary = _find_cli_binary()
    if not binary:
        return {"ok": False, "node": NODE_NAME, "error": "Neither agy nor claude CLI is installed on this node."}

    prompt = (
        ASK_SYSTEM.format(node=NODE_NAME)
        + "\nLIVE TELEMETRY SNAPSHOT:\n"
        + json.dumps(telemetry, indent=2, default=str)[:8000]
        + f"\n\nQUESTION FROM SANJAR:\n{question.strip()}\n"
    )

    for attempt in (0, 1):
        cmd = _build_ask_cmd(kind, binary, prompt)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(HERE),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.DEVNULL,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=ASK_TIMEOUT)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            log.warning("/ask timed out after %.0fs on %s", ASK_TIMEOUT, NODE_NAME)
            return {"ok": False, "node": NODE_NAME, "error": "Node agent timed out answering the question."}
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            raise

        raw = out.decode(errors="replace")
        is_err = _is_cli_error(kind, proc.returncode, raw)
        if attempt == 0 and kind == "agy" and is_err and accounts.LIMIT_TEXT.search(raw):
            sw = await accounts.handle_usage_limit(accounts.active_email(), reason="node_ask_quota")
            if sw.switched:
                log.info("/ask switched account to %s and retrying on %s", sw.new_email, NODE_NAME)
                continue
            if sw.fallback_engine == "claude" and (claude_bin := accounts.claude_cli()):
                kind, binary = "claude", claude_bin
                log.info("/ask falling back to Claude on %s", NODE_NAME)
                continue
        parsed = _parse_cli_output(kind, raw)
        if proc.returncode != 0 and not parsed:
            log.warning("/ask failed (rc=%s) on %s", proc.returncode, NODE_NAME)
            return {"ok": False, "node": NODE_NAME, "error": f"CLI exited {proc.returncode}"}
        log.info("/ask answered on %s (%d chars)", NODE_NAME, len(parsed))
        return {"ok": True, "node": NODE_NAME, "answer": parsed or "(empty answer)"}
    return {"ok": False, "node": NODE_NAME, "error": "Node agent exhausted retries."}


@dataclass
class ClusterOps:
    """Injectable hooks so the 3-tier failover supervisor is cleanly testable."""

    node_name: str = field(default_factory=lambda: NODE_NAME)
    started_at: float = field(default_factory=time.time)
    now: Callable[[], float] = time.time
    is_jarvis_running: Callable[[], bool] = _local_jarvis_running
    start_jarvis: Callable[[], bool] = _start_local_jarvis
    stop_jarvis: Callable[[], None] = _stop_local_jarvis
    check_internet: Callable[[], Awaitable[bool]] = cluster.check_internet
    has_session: Callable[[], bool] = _local_session_exists
    fetch_peer_status: Callable[[str], Awaitable[dict | None]] = None
    yield_and_pull_peer: Callable[[str], Awaitable[bool]] = None
    restart_node_agent: Callable[[], None] | None = None

    def __post_init__(self) -> None:
        if self.fetch_peer_status is None:
            self.fetch_peer_status = self._default_fetch_peer_status
        if self.yield_and_pull_peer is None:
            self.yield_and_pull_peer = self._default_yield_and_pull

    async def _default_fetch_peer_status(self, url: str) -> dict | None:
        import httpx

        try:
            async with httpx.AsyncClient() as client:
                r = await client.get(f"{url}/cluster/status", headers=cluster.auth_headers(), timeout=5.0)
                r.raise_for_status()
                return r.json()
        except Exception as e:
            log.debug("peer status check %s failed: %s", url, e)
            return None

    async def _default_yield_and_pull(self, url: str) -> bool:
        import httpx

        headers = cluster.auth_headers()
        try:
            async with httpx.AsyncClient() as client:
                # The big files first, while the other node still runs Jarvis: nobody runs it once it has yielded.
                try:
                    await cluster.pull_files_from(client, url, headers)
                except Exception as e:
                    log.warning("copying files from %s before the handover failed: %s", url, e)
                yr = await client.post(
                    f"{url}/cluster/yield",
                    json={"requester": self.node_name, "tier": cluster.tier_of(self.node_name)},
                    headers=headers,
                    timeout=30.0,
                )
                yr.raise_for_status()
                sr = await client.get(f"{url}/cluster/state", headers=headers, timeout=cluster.SYNC_TIMEOUT)
                sr.raise_for_status()
                await asyncio.to_thread(state_sync.unpack_state, sr.content)
                await cluster.pull_files_from(client, url, headers)
            return True
        except Exception as e:
            log.warning("yield/pull from %s failed: %s", url, e)
            return False


async def _promote(ops: ClusterOps, node: str, now: float, why: str, reclaim_from: list[str] = ()) -> str:
    if not await ops.check_internet():
        return "no-internet"
    if not ops.has_session():
        log.warning("cannot promote %s: Telethon session %s.session missing (run scripts/mint_node_sessions.py from Mac)", node, SESSION)
        return "missing-session"
    for url in reclaim_from:                      # only once we know we can really start
        log.info("%s reclaiming active duty from a lower-priority node", node)
        await ops.yield_and_pull_peer(url)
    log.warning("promoting %s -> starting jarvis.service (%s)", node, why)
    if ops.start_jarvis():
        lease = cluster.load_lease()
        lease["active_holder"] = node
        lease["last_seen"][node] = now
        lease["server_authored_ts"] = now
        lease["reclaim_at"] = 0.0
        lease["failback_since"] = 0.0
        cluster.save_lease(lease)
        return "promoted"
    return "start-failed"


async def supervisor_tick(ops: ClusterOps) -> str:
    """Single failover decision pass. Returns action taken for observability/tests.

    The order comes from cluster.tier_order() (JARVIS_PRIMARY). The primary server starts Jarvis
    whenever it isn't running (acquire_before_start then yields whoever covered for it); a node it
    can't reach directly (the Mac) is first asked to hand back through its heartbeats (reclaim).
    A standby server starts Jarvis only once every higher-priority node is gone: no fresh heartbeat
    here or at any peer, not running at a reachable higher peer, plus a stagger per tier. If not one of
    several peers answers, this node is the one that's cut off and it doesn't start."""
    node = ops.node_name.lower()
    order = cluster.tier_order()
    if node == "mac":
        return "mac-noop"                 # the Mac has no node agent; its Jarvis waits in cluster.wait_while_standby()
    if node not in order:
        return "unknown-node"

    lease = cluster.load_lease()
    now = ops.now()

    if ops.is_jarvis_running():
        lease["active_holder"] = node
        lease["server_authored_ts"] = max(float(lease.get("server_authored_ts") or 0.0), now)
        lease["reclaim_at"] = 0.0
        lease["failback_since"] = 0.0
        cluster.save_lease(lease)
        return "holding-active"

    if now < float(lease.get("yield_until") or 0.0):
        return "yield-cooldown"

    last_seen = lease.get("last_seen", {})
    urls = cluster.node_urls()
    my_tier = cluster.tier_of(node)
    higher = list(order[:my_tier - 1])

    if not higher:                                    # the primary
        reclaim_at = float(lease.get("reclaim_at") or 0.0)
        if reclaim_at and (now - reclaim_at > cluster.LEASE_TTL or now < reclaim_at):
            lease["reclaim_at"] = 0.0
            cluster.save_lease(lease)

        if not ops.has_session():
            if float(lease.get("reclaim_at") or 0.0) or float(lease.get("failback_since") or 0.0):
                lease["reclaim_at"] = 0.0
                lease["failback_since"] = 0.0
                cluster.save_lease(lease)
            log.warning("cannot promote %s: Telethon session %s.session missing (run scripts/mint_node_sessions.py from Mac)", node, SESSION)
            return "missing-session"

        holder = str(lease.get("active_holder") or "")
        held = float(last_seen.get(holder) or 0.0) if holder else 0.0
        active_standby = holder if (holder and holder != node and held and now - held <= cluster.LEASE_TTL) else ""
        lower_peers = [peer for peer in order if peer != node and peer in urls]
        lower_active: list[str] = []
        peer_statuses: list[dict | None] = []
        if lower_peers:
            peer_statuses = await asyncio.gather(*(ops.fetch_peer_status(urls[p]) for p in lower_peers))
            for peer, st in zip(lower_peers, peer_statuses):
                if not st:
                    continue
                if st.get("jarvis_running") or st.get("active_holder") == peer:
                    lower_active.append(urls[peer])
                    active_standby = active_standby or peer
        any_peer_responded = any(st is not None for st in peer_statuses)
        since = float(lease.get("failback_since") or 0.0)
        need_stabilize = bool(active_standby) or (since > 0.0 and bool(lower_peers) and not any_peer_responded)
        if since or active_standby or float(lease.get("reclaim_at") or 0.0):
            if not await ops.check_internet():
                if since or float(lease.get("reclaim_at") or 0.0):
                    lease["failback_since"] = 0.0
                    lease["reclaim_at"] = 0.0
                    cluster.save_lease(lease)
                return "no-internet"
        if need_stabilize and FAILBACK_DELAY > 0:
            if not since:
                lease["failback_since"] = now
                cluster.save_lease(lease)
                log.info("primary %s is back: stabilizing for %ds before reclaiming from %s",
                         node, FAILBACK_DELAY, active_standby or "standby")
                return "failback-stabilizing"
            if now - since < FAILBACK_DELAY:
                return "failback-stabilizing"
        elif since and not need_stabilize:
            lease["failback_since"] = 0.0
            cluster.save_lease(lease)
        if holder and holder != node and holder not in urls and held and now - held <= cluster.LEASE_TTL:
            if not float(lease.get("reclaim_at") or 0.0):
                lease["reclaim_at"] = now
                cluster.save_lease(lease)
                log.info("primary %s is back: asking %s to hand Jarvis back", node, holder)
            return "reclaiming"
        return await _promote(ops, node, now, "primary", lower_active)

    if float(lease.get("reclaim_at") or 0.0) or float(lease.get("failback_since") or 0.0):
        # Never carry a primary's reclaim/stabilization state while running as a non-primary standby.
        lease["reclaim_at"] = 0.0
        lease["failback_since"] = 0.0
        cluster.save_lease(lease)

    extra = NAMANGAN_EXTRA_WAIT * (my_tier - 2)       # tier 2 waits LEASE_TTL, tier 3 a bit longer
    if all(not float(last_seen.get(h) or 0.0) for h in higher) and (now - ops.started_at) < BOOT_GRACE:
        return "boot-grace"
    for h in higher:
        seen = float(last_seen.get(h) or 0.0)
        if seen and now - seen <= cluster.LEASE_TTL + extra:
            return f"wait-{h}"

    # Our own connection first, the peers after it: the other way round, a connection that came back in between
    # made a cut-off node believe everyone else was dead.
    if not await ops.check_internet():
        return "no-internet"
    peers_to_check = [peer for peer in order if peer != node and peer in urls]
    peer_statuses = await asyncio.gather(*(ops.fetch_peer_status(urls[p]) for p in peers_to_check))
    if len(peers_to_check) >= ISOLATED_MIN_PEERS and not any(peer_statuses):
        return "isolated"                 # all of them silent at once: it's our connection, not theirs
    lower_active: list[str] = []
    for peer, st in zip(peers_to_check, peer_statuses):
        if not st:
            continue
        if st.get("primary") and st["primary"] != order[0]:
            # nodes that disagree on the primary (stale JARVIS_PRIMARY / nodes.json) make each other fail over in a loop
            log.error("cluster config mismatch: %s says the primary is %s, this node (%s) says %s: fix JARVIS_PRIMARY / config/nodes.json",
                      peer, st["primary"], node, order[0])
        ages = st.get("ages") or {}
        for h in higher:
            age = ages.get(h)
            if age is not None and age <= cluster.LEASE_TTL + extra:
                return f"wait-{h}-peer"
        running_there = st.get("jarvis_running") or st.get("active_holder") == peer
        if cluster.tier_of(peer) < my_tier:
            if running_there:
                return f"{peer}-active-on-peer"
            if now >= float(st.get("yield_until") or 0.0) and \
                    (now - ops.started_at) < (BOOT_GRACE + cluster.LEASE_TTL + extra):
                return f"defer-to-{peer}"     # it's healthy and may promote itself; give it a window
        elif running_there:
            lower_active.append(urls[peer])

    return await _promote(ops, node, now, f"{', '.join(higher)} unavailable", lower_active)


def _safe_dev_path(rel: str) -> Path:
    p = (DEV / rel).resolve()
    dev_root = DEV.resolve()
    if p != dev_root and dev_root not in p.parents:
        raise ValueError(f"Path outside ~/dev rejected: {rel!r}")
    return p


def worker_files_put(data: dict) -> dict:
    """Receive a ticket's .env files (mode "env"), secret files of any depth (mode "secrets") or a non-git folder (mode "tree", mirrored) from the active node
    (core/filesync.py; replaced ssh/rsync, which the fleet's SSH policy blocks between most servers)."""
    try:
        mode = data.get("mode") or "env"
        target = _safe_dev_path(str(data.get("rel") or ""))
        if target == DEV.resolve():
            raise ValueError("refusing to write ~/dev itself")
        if filesync.is_same_repo(target, HERE):
            # Jarvis's own .env holds host-specific JARVIS_NODE_NAME / JARVIS_SESSION_NAME.
            if mode == "tree":
                raise ValueError("refusing to overwrite Jarvis's own repo")
            return {"ok": True, "written": [], "skipped": "jarvis"}
        if mode == "secrets":
            return {"ok": True, "written": filesync.unpack_secrets(target, str(data.get("tar_b64") or ""))}
        if mode == "tree":
            if filesync.is_git_checkout(target):
                # Mirroring deletes whatever the sender lacks: it wiped ~9k tracked files of a checkout (ticket 163d8705).
                return {"ok": True, "files": 0, "skipped": "git checkout"}
            return {"ok": True, "files": filesync.mirror_tree(target, str(data.get("tar_b64") or ""))}
        return {"ok": True, "written": filesync.unpack_env(target, str(data.get("tar_b64") or ""))}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}


def worker_files_get(data: dict) -> dict:
    """Send a non-git folder back to the active node after a worker finished (mirror of worker_files_put)."""
    try:
        target = _safe_dev_path(str(data.get("rel") or ""))
        if target == DEV.resolve() or not target.is_dir():
            return {"ok": False, "error": "no such folder"}
        return {"ok": True, "tar_b64": filesync.pack_tree(target)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}


def project_guide_rpc(data: dict, skill: bool = False) -> dict:
    """A project's AGENTS.md / skill list (or one skill's text) from this node's folders, secrets hidden (ticket 203660ef)."""
    from core import projectguide
    project = str(data.get("project") or "")
    if skill:
        text = projectguide.skill_local(project, str(data.get("skill") or ""))
        return {"ok": True, "text": text}
    return {"ok": True, **projectguide.guide_local(project)}


def _git_cmd(repo: Path, *args: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout)


_git_root = gitsync.git_root


def _toolchain_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    home = str(Path.home())
    gh = shutil.which("gh") or "/usr/bin/gh"
    sdk = f"{home}/Android/Sdk"
    env = dict(os.environ)
    env["ANDROID_HOME"] = sdk
    env["ANDROID_SDK_ROOT"] = sdk
    env["PATH"] = f"{home}/flutter/bin:{sdk}/platform-tools:{sdk}/cmdline-tools/latest/bin:{home}/.local/bin:{env.get('PATH', '')}"
    env.update({
        "GIT_CONFIG_COUNT": "3",
        "GIT_CONFIG_KEY_0": "url.https://github.com/.insteadOf",
        "GIT_CONFIG_VALUE_0": "git@github.com:",
        "GIT_CONFIG_KEY_1": "credential.https://github.com.helper",
        "GIT_CONFIG_VALUE_1": "",
        "GIT_CONFIG_KEY_2": "credential.https://github.com.helper",
        "GIT_CONFIG_VALUE_2": f"!{gh} auth git-credential",
    })
    if extra:
        env.update(extra)
    return env


def _load_json_dict(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _save_json_dict(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def _remote_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    with contextlib.suppress(ChildProcessError):
        waited, _ = os.waitpid(pid, os.WNOHANG)
        if waited == pid:
            return False
    stat_file = Path(f"/proc/{pid}/stat")
    if stat_file.exists():
        with contextlib.suppress(OSError):
            txt = stat_file.read_text()
            rparen = txt.rfind(")")
            if rparen != -1 and txt[rparen + 2 : rparen + 3] == "Z":
                return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    if not stat_file.exists():
        with contextlib.suppress(Exception):
            out = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True, timeout=5.0).stdout.strip()
            if not out or "Z" in out:
                return False
    return True


def worker_can_parallel(data: dict) -> dict:
    """Whether a second worker can get its own worktree here: the project's main folder is a git repo on this node
    (ticket c0521e21; the runner used to check its own disk, where a remote-hosted project's code isn't)."""
    folders = [str(f) for f in (data.get("folders") or []) if str(f).strip()]
    if not folders:
        return {"ok": True, "parallel": False, "why": "the project has no folders"}
    try:
        target = _safe_dev_path(folders[0])
    except Exception as e:
        return {"ok": True, "parallel": False, "why": str(e)[:120]}
    ok = _git_root(target) is not None
    return {"ok": True, "parallel": ok, "why": "" if ok else f"{folders[0]} is not a git repo on {NODE_NAME}"}


def worker_prepare(data: dict) -> dict:
    """Sync GitHub repos to dev branch and optionally create parallel ticket worktrees."""
    ref = str(data.get("ref") or "").strip()
    folders = [str(f) for f in (data.get("folders") or []) if str(f).strip()]
    origins = {str(k): str(v) for k, v in (data.get("origin_urls") or {}).items() if v}
    parallel = bool(data.get("parallel"))

    resolved: list[Path] = []
    for rel in folders:
        target = _safe_dev_path(rel)
        origin_url = origins.get(rel, "")
        if origin_url and not (target / ".git").exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(
                ["git", "clone", origin_url, str(target)],
                env=_toolchain_env(),
                capture_output=True,
                text=True,
                timeout=240.0,
            )
            if r.returncode != 0:
                return {"ok": False, "error": f"git clone {rel} failed: {r.stderr.strip()[:240]}"}
        if (target / ".git").exists():
            subprocess.run(
                ["git", "-C", str(target), "fetch", "--prune", "origin"],
                env=_toolchain_env(),
                capture_output=True,
                text=True,
                timeout=90.0,
            )
            if not parallel:
                dirty = _git_cmd(target, "status", "--porcelain").stdout.strip()
                has_origin_dev = _git_cmd(target, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/dev").returncode == 0
                if not dirty and has_origin_dev:
                    _git_cmd(target, "checkout", "-B", "dev", "origin/dev")
        else:
            target.mkdir(parents=True, exist_ok=True)
        resolved.append(target)

    if not resolved:
        resolved = [DEV]

    if ref:
        with _workers_file() as workers:     # this ticket runs again: its old worktree is about to be used, not dropped
            if isinstance(old := workers.get(ref), dict):
                old["prepared"] = time.time()
                old.pop("unwanted", None)

    worktrees: list[list[str]] = []
    if parallel and ref:
        for d in resolved:
            repo = _git_root(d)
            if not repo or any(Path(a) == repo for a, _ in worktrees):
                continue
            wt = repo.parent / f"{repo.name}-wt-{ref}"
            if not (wt / ".git").exists():
                branch = f"ticket-{ref}"
                has_b = _git_cmd(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
                base = (
                    "origin/dev"
                    if _git_cmd(repo, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/dev").returncode == 0
                    else "dev"
                    if _git_cmd(repo, "rev-parse", "--verify", "--quiet", "refs/heads/dev").returncode == 0
                    else "HEAD"
                )
                args = ["worktree", "add", str(wt), branch] if has_b else ["worktree", "add", "-b", branch, str(wt), base]
                r = _git_cmd(repo, *args)
                if r.returncode != 0:
                    return {"ok": False, "error": f"worktree add failed in {repo}: {r.stderr.strip()[:240]}"}
            worktrees.append([str(repo), str(wt)])

    def _in_tree(d: Path) -> Path:
        for repo_s, wt_s in worktrees:
            repo, wt = Path(repo_s), Path(wt_s)
            if d == repo or repo in d.parents:
                return wt / d.relative_to(repo)
        return d

    final_dirs = [str(_in_tree(d)) for d in resolved]
    return {"ok": True, "dirs": final_dirs, "worktrees": worktrees, "host": NODE_NAME}


@contextlib.contextmanager
def _workers_file():
    """remote_workers.json, locked for a read-change-write. Requests run in threads, and `--rpc` calls in processes
    of their own: unlocked, a start that had read the file before a cleanup wrote it put the finished worker's
    entry back, for ever (ticket ce881bd7). Yields the dict; what it holds at the end is saved if it changed."""
    REMOTE_WORKERS.parent.mkdir(parents=True, exist_ok=True)
    with REMOTE_WORKERS.with_suffix(".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        workers = _load_json_dict(REMOTE_WORKERS)
        before = json.dumps(workers)
        yield workers
        if json.dumps(workers) != before:
            _save_json_dict(REMOTE_WORKERS, workers)


def _entry_alive(w: dict | None) -> bool:
    """The entry's own worker is running: its pid is alive and still the same process."""
    w = w or {}
    return _remote_pid_alive(int(w.get("pid") or 0)) and not procid.reused(w)


def _in_our_cgroup(pid: int) -> bool:
    """True also when that can't be told: then a restart of this agent may take the process with it."""
    try:
        return Path(f"/proc/{pid}/cgroup").read_text() == Path("/proc/self/cgroup").read_text()
    except OSError:
        return True


def _stop_pid_group(pid: int) -> bool:
    if pid <= 0 or not _remote_pid_alive(pid):
        return False
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGTERM)
    time.sleep(0.4)
    if _remote_pid_alive(pid):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)
        _remote_pid_alive(pid)
    return True


NODE_BOOT = time.time()   # when this agent process started: a worker that started earlier and died was cut off by a restart


def _scoped_cmd(cmd: list[str], ref: str) -> tuple[list[str], dict]:
    return workerscope.scoped_cmd(cmd, ref)


def worker_start(data: dict) -> dict:
    """Spawn a detached AI worker on this server writing stream-json output to remote LOGS."""
    project = str(data.get("project") or "")
    ref = str(data.get("ref") or "").strip()
    cwd = str(data.get("cwd") or DEV)
    add_dirs = [str(d) for d in (data.get("add_dirs") or [])]
    prompt = str(data.get("prompt") or "")
    model = str(data.get("model") or AGY_WORKER_MODEL)
    claude_model = str(data.get("claude_model") or "").strip()
    session_id = str(data.get("session_id") or "").strip()
    attempt = int(data.get("attempt") or 0)
    app_chat = str(data.get("app_chat") or "")
    home = str(data.get("home") or "").rstrip("/")
    if home and home != str(HERE):
        # the prompt names Jarvis's scripts (heavy.py, send_file.py, board.py...) and the shots folder by the
        # sending node's path; here they live in this node's checkout (ticket 757ea014)
        prompt = prompt.replace(home, str(HERE))

    req_engine = str(data.get("engine") or "").strip().lower()
    if (req_engine == "claude" or (not req_engine and accounts.active_engine() == "claude")) and (cb := accounts.claude_cli()):
        kind, binary = "claude", cb
    else:
        kind, binary = _find_cli_binary()
    if not binary:
        return {"ok": False, "error": f"Neither agy nor claude CLI found on {NODE_NAME}"}
    if not Path(cwd).is_dir():
        return {"ok": False, "error": f"Working directory not found on {NODE_NAME}: {cwd}"}

    if kind == "agy":
        cmd = [binary, "-p", prompt, "--model", model, "--output-format", "stream-json", "--dangerously-skip-permissions"]
        for extra in add_dirs:
            cmd += ["--add-dir", extra]
        if session_id:
            cmd += ["--conversation", session_id]
    else:
        from core import hookset
        # --model: without it the CLI picks its own default (Sonnet), not the model the lead asked for (00b07e81)
        cmd = [binary, "-p", prompt, *(["--model", claude_model] if claude_model else []),
               "--settings", hookset.SETTINGS,
               "--setting-sources", "", "--strict-mcp-config",
               "--output-format", "stream-json", "--verbose",
               "--permission-mode", "bypassPermissions",
               "--disallowedTools", *claudecli.DISALLOWED_TOOLS]
        for extra in add_dirs:
            cmd += ["--add-dir", extra]
        if session_id:
            cmd += ["--resume", session_id]

    if not attempt:
        old = _load_json_dict(REMOTE_WORKERS).get(ref) or {}
        if not procid.reused(old) and _stop_pid_group(int(old.get("pid") or 0)):
            log.info("stopped previous worker %s pid=%s before restart", ref, old["pid"])

    LOGS.mkdir(parents=True, exist_ok=True)
    SHOTS.mkdir(parents=True, exist_ok=True)
    (SHOTS / ref).mkdir(parents=True, exist_ok=True)
    log_path = LOGS / f"{project}-{ref}.jsonl"
    if not attempt:
        log_path.unlink(missing_ok=True)
    offset = log_path.stat().st_size if (attempt and log_path.exists()) else 0

    env = _toolchain_env({
        "JARVIS_OWNER": ref,
        "JARVIS_APP_CHAT": app_chat,
        "JARVIS_NODE_NAME": NODE_NAME,
    })
    cmd, scope_env = _scoped_cmd(logmask.wrap(cmd), ref)
    env.update(scope_env)
    if hands.IS_MAC:
        env = hands.env(ref, env)
    with log_path.open("ab") as out:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    entry = {
        "pid": proc.pid,
        "born": procid.identity(proc.pid),
        "project": project,
        "ref": ref,
        "log": str(log_path),
        "cwd": cwd,
        "offset": offset,
        "attempt": attempt,
        "worktrees": data.get("worktrees") or [],
        "started": time.time(),
        "host": NODE_NAME,
        "scope": workerscope.unit_of(cmd),
    }
    with _workers_file() as workers:
        workers[ref] = entry
    if sys.platform == "darwin":            # the Mac answers by --rpc only: no agent runs there to do this by itself
        drop_gone_workers(skip=ref)
    log.info("started remote worker %s [%s] pid=%s cwd=%s", ref, project, proc.pid, cwd)
    return {"ok": True, "pid": proc.pid, "log": str(log_path), "offset": offset, "host": NODE_NAME}


def _log_has_result(path: Path) -> bool:
    try:
        txt = path.read_text(errors="replace").replace('"type": "result"', '"type":"result"')
        return '"type":"result"' in txt
    except OSError:
        return False


def worker_status(ref: str, offset: int = 0) -> dict:
    """Read incremental stream-json log bytes and liveness for a remote worker."""
    workers = _load_json_dict(REMOTE_WORKERS)
    w = workers.get(ref)
    if not w:
        return {"ok": True, "known": False, "alive": False, "chunk": "", "next_offset": offset, "shots": []}
    pid = int(w.get("pid") or 0)
    _last_poll[ref] = time.time()
    alive = _entry_alive(w)
    if not alive:
        workerscope.stop_if_ended(w)      # test browsers it left behind keep the scope (and the CPU) busy
    log_path = Path(w.get("log") or "")
    chunk = ""
    next_offset = max(0, int(offset))
    file_size = 0
    log_mtime = 0.0
    if log_path.is_file():
        st = log_path.stat()
        file_size = st.st_size
        log_mtime = st.st_mtime
        if file_size > next_offset:
            with log_path.open("rb") as f:
                f.seek(next_offset)
                raw = f.read(512 * 1024)
            next_offset += len(raw)
            chunk = raw.decode(errors="replace")
    shots_dir = SHOTS / ref
    shots = sorted(p.name for p in shots_dir.glob("*.png")) if shots_dir.is_dir() else []
    # it died without a final result and started before this agent did: the agent's restart cut it off (not a real failure)
    interrupted = bool(not alive and float(w.get("started") or 0) < NODE_BOOT and not _log_has_result(log_path))
    return {
        "ok": True,
        "known": True,
        "alive": alive,
        "interrupted": interrupted,
        "pid": pid,
        "chunk": chunk,
        "next_offset": next_offset,
        "file_size": file_size,
        "log_mtime": log_mtime,
        "shots": shots,
        "host": NODE_NAME,
    }


def _remove_worktrees(ref: str, w: dict) -> list[str]:
    """The ticket's worktrees go unless they hold uncommitted work, its branch only if merged. Returns what was kept."""
    kept: list[str] = []
    for repo_s, wt_s in w.get("worktrees") or []:
        repo, wt = Path(repo_s), Path(wt_s)
        if not wt.exists():
            continue
        r = _git_cmd(repo, "worktree", "remove", str(wt))
        if r.returncode != 0:
            kept.append(f"worktree {wt} kept ({r.stderr.strip()[:120]})")
        else:
            branch = f"ticket-{ref}"
            base = "dev" if _git_cmd(repo, "rev-parse", "--verify", "--quiet", "refs/heads/dev").returncode == 0 else "HEAD"
            merged = _git_cmd(repo, "branch", "--merged", base, "--format=%(refname:short)").stdout.split()
            if branch in merged:
                _git_cmd(repo, "branch", "-D", branch)
    return kept


def worker_cleanup(ref: str, remove_worktrees: bool = True, stop_proc: bool = False, pid: int = 0,
                   park: bool = False) -> dict:
    """The runner is done with this worker: optionally stop it, then drop its worktrees and its entry.

    `pid` says which worker it means: a cleanup that arrives late (the node was unreachable, ticket ce881bd7) must not
    touch a newer worker of the same ticket. A worker still running that isn't to be stopped keeps its entry and
    worktree, marked unwanted: drop_gone_workers() takes them once it is gone."""
    w = _load_json_dict(REMOTE_WORKERS).get(ref) or {}
    if pid and w and int(w.get("pid") or 0) != pid:
        return {"ok": True, "stopped": False, "kept": [], "host": NODE_NAME, "newer": True}
    if hands.IS_MAC and (stop_proc or not _entry_alive(w)):
        # its commands lead their own process groups: found by parentage and session, detached ones too (1f6f9959)
        hands.stop_owner(ref, int(w.get("pid") or 0) if stop_proc and not procid.reused(w) else 0)
    stopped = _stop_pid_group(int(w.get("pid") or 0)) if stop_proc and not procid.reused(w) else False

    if sys.platform == "darwin" and (stop_proc or remove_worktrees):
        # a ticket of a Mac project run for a server's Jarvis: close the real-Chrome windows it opened, as the
        # Mac's own runner does after each ticket
        _run_cmd([sys.executable, str(HERE / "scripts" / "real_chrome.py"), "close", "--owner", ref], timeout=60.0)

    kept: list[str] = []
    if park and w and not w.get("worktrees") and w.get("cwd") and not _entry_alive(w):
        # it ran in the main checkout and was stopped: its edits must not block every later merge (ticket b874cfda)
        if repo := _git_root(Path(str(w["cwd"]))):
            if note := parkwork.park_unfinished(repo, ref):
                kept.append(note)
    if remove_worktrees and w:
        if _entry_alive(w):
            with _workers_file() as workers:
                if (workers.get(ref) or {}).get("pid") == w.get("pid"):
                    workers[ref]["unwanted"] = True
            return {"ok": True, "stopped": stopped, "kept": kept, "host": NODE_NAME, "running": True}
        kept += _remove_worktrees(ref, w)
        _drop_entry(ref, w)
    return {"ok": True, "stopped": stopped, "kept": kept, "host": NODE_NAME}


def _drop_entry(ref: str, w: dict) -> None:
    workerscope.stop_if_ended(w)
    with _workers_file() as workers:
        if (workers.get(ref) or {}).get("pid") == w.get("pid"):      # not a newer worker started meanwhile
            workers.pop(ref, None)
    _last_poll.pop(ref, None)


_last_poll: dict[str, float] = {}   # ref -> when a runner last asked about it (this process only)
GONE_KEEP = 24 * 3600               # a dead worker's entry waits this long for a runner to read its last output
SWEEP_EVERY = 10 * 60


def drop_gone_workers(skip: str = "") -> list[str]:
    """Drop entries whose worker is really gone and that no runner will ask about any more (ticket ce881bd7). The
    runner's cleanup call is the normal way out; this node settles by itself what no call can: entries from before
    that call existed, of a runner that never came back, or marked unwanted while their worker still ran."""
    now, dropped = time.time(), []
    if sys.platform.startswith("linux"):
        for unit in workerscope.sweep(STATE):
            log.info("stopped worker scope %s: no running worker owns it", unit)
    for ref, w in _load_json_dict(REMOTE_WORKERS).items():
        if ref == skip or not isinstance(w, dict) or _entry_alive(w):
            continue
        if not w.get("unwanted"):
            seen = max(float(w.get("started") or 0), float(w.get("prepared") or 0), _last_poll.get(ref, 0.0))
            with contextlib.suppress(OSError):
                seen = max(seen, Path(w.get("log") or "").stat().st_mtime)
            if now - seen < GONE_KEEP:
                continue                    # its runner may still come for the end of its log
        kept = _remove_worktrees(ref, w)
        _drop_entry(ref, w)
        dropped.append(ref)
        log.info("dropped worker entry %s: pid %s is gone%s", ref, w.get("pid"), f" ({'; '.join(kept)})" if kept else "")
    return dropped


def worker_shot_bytes(ref: str, name: str) -> bytes | None:
    if not name or "/" in name or "\\" in name or ".." in name:
        return None
    p = (SHOTS / ref / name).resolve()
    base = (SHOTS / ref).resolve()
    if base not in p.parents or not p.is_file():
        return None
    return p.read_bytes()


def run_board_cli(argv: list[str], stdin: str = "") -> dict:
    """scripts/board.py here, for a node that doesn't run Jarvis (core/relay.py): this node's boards.db is the live one."""
    try:
        r = subprocess.run([sys.executable, str(HERE / "scripts" / "board.py"), *argv], input=stdin, text=True,
                           capture_output=True, timeout=60, cwd=str(HERE), env={**os.environ, relay.NO_RELAY: "1"})
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "board.py took too long"}
    return {"ok": True, "rc": r.returncode, "out": r.stdout, "err": r.stderr}


def publish_relayed(body: dict) -> dict:
    """scripts/publish_app.py here for a node that doesn't run Jarvis: the phones get their updates from this node
    (ticket 14b8850d). The APK comes as base64; the script reads its version and package from it, as always."""
    import tempfile
    try:
        data = base64.b64decode(str(body.get("b64") or ""), validate=True)
    except ValueError:
        return {"ok": False, "error": "the APK isn't valid base64"}
    if not data:
        return {"ok": False, "error": "no APK"}
    with tempfile.TemporaryDirectory(prefix="relayed-apk-") as d:
        apk = Path(d) / "app-release.apk"
        apk.write_bytes(data)
        try:
            r = subprocess.run([sys.executable, str(HERE / "scripts" / "publish_app.py"), str(apk),
                                str(body.get("notes") or "")], text=True, capture_output=True, timeout=120,
                               cwd=str(HERE), env={**os.environ, relay.NO_RELAY: "1",
                                    **({"JARVIS_APK_VERSION": str(body["version"])} if body.get("version") else {})})
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "publish_app.py took too long"}
    return {"ok": True, "rc": r.returncode, "out": r.stdout, "err": r.stderr}


def relayed_ask(body: dict) -> dict:
    """core/asks.py's open/close for a node that doesn't run Jarvis: the asks live where Jarvis runs."""
    from core import asks                      # here Jarvis runs, so relay.target() is "": done here, never passed on
    key = str(body.get("key") or "")
    if not key:
        return {"ok": False, "error": "no key"}
    if body.get("kind") == "open":
        changed = asks.open_ask(key, str(body.get("owner") or ""), str(body.get("text") or ""))
    else:
        changed = asks.close_ask(key)
    return {"ok": True, "changed": changed}


def _unauthorized() -> JSONResponse:
    return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)


def safe_restart(ticket: str = "") -> dict:
    """Schedule this node's waiting safe restart for a peer that can't SSH here (ticket bbe9f11e). It runs in its own
    systemd unit, so it outlives this agent, and still waits for calls and chat answers."""
    env = dict(os.environ, JARVIS_NODE_NAME=NODE_NAME, JARVIS_NO_FORWARD="1",
               JARVIS_RESTART_DELAY="10")           # let this answer out first: the restart kills this agent
    if ticket:
        env["JARVIS_RESTART_TICKET"] = ticket
    try:
        r = subprocess.run(
            ["sh", str(HERE / "scripts" / "safe_restart_namangan.sh"), "forwarded", "0"],
            env=env,
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "node": NODE_NAME, "output": f"{type(e).__name__}: {e}"[:500]}
    return {"ok": r.returncode == 0, "node": NODE_NAME, "output": (r.stdout + r.stderr).strip()[-1000:]}


def _auth_ok(request: Request) -> bool:
    return cluster.verify_bearer(request.headers.get("authorization", ""))


def build_app(ops: ClusterOps | None = None) -> Starlette:
    """Create Starlette HTTP app for the Node Agent."""
    runtime = ops or ClusterOps()
    mac_queue = maclink.MacQueue()      # jobs this server's Jarvis gives the Mac (ticket 757ea014)

    async def health(request: Request) -> JSONResponse:
        lease = cluster.load_lease()
        return JSONResponse({
            "ok": True,
            "node": runtime.node_name,
            "tier": cluster.tier_of(runtime.node_name),
            "jarvis_running": runtime.is_jarvis_running(),
            "session_ready": runtime.has_session(),
            "active_holder": lease.get("active_holder", ""),
            "claude_version": await asyncio.to_thread(claudecli.version),
        })

    async def status(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        return JSONResponse(await collect_telemetry())

    async def ask(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        body = await request.json()
        question = str(body.get("question") or "").strip()
        if not question:
            return JSONResponse({"ok": False, "error": "missing question"}, status_code=400)
        return JSONResponse(await answer_question(question))

    async def cluster_status(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        lease = cluster.load_lease()
        now = runtime.now()
        last_seen = lease.get("last_seen", {})
        ages = {k: (round(now - float(v), 2) if v else None) for k, v in last_seen.items()}
        return JSONResponse({
            "ok": True,
            "node": runtime.node_name,
            "tier": cluster.tier_of(runtime.node_name),
            "primary": cluster.primary_node(),
            "jarvis_running": runtime.is_jarvis_running(),
            "active_holder": lease.get("active_holder", ""),
            "last_seen": last_seen,
            "ages": ages,
            "state_seq": lease.get("state_seq", 0),
            "state_ts": lease.get("state_ts", 0.0),
            "server_authored_ts": lease.get("server_authored_ts", 0.0),
            "yield_until": lease.get("yield_until", 0.0),
        })

    async def cluster_heartbeat(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        data = await request.json()
        holder = str(data.get("holder") or "").lower()
        holder_tier = int(data.get("tier") or cluster.tier_of(holder))
        my_tier = cluster.tier_of(runtime.node_name)
        lease = cluster.load_lease()
        now = runtime.now()

        if data.get("released") and holder:
            # a lower node handed Jarvis back to us (cluster.hand_back): its lease ends now
            lease["last_seen"][holder] = 0.0
            if lease.get("active_holder") == holder:
                lease["active_holder"] = ""
            lease["reclaim_at"] = 0.0
            cluster.save_lease(lease)
            return JSONResponse({"ok": True, "need_yield": False, "active_holder": lease["active_holder"]})

        if holder:
            lease["last_seen"][holder] = now

        # Only the primary node with a valid session and fresh reclaim_at may tell a known lower-tier holder to hand back.
        reclaim_at = float(lease.get("reclaim_at") or 0.0)
        if reclaim_at:
            reclaim_valid = (
                cluster.is_primary(runtime.node_name)
                and runtime.has_session()
                and 0.0 <= (now - reclaim_at) <= cluster.LEASE_TTL
                and holder in cluster.tier_order()
                and holder_tier > my_tier
                and holder != runtime.node_name
            )
            if reclaim_valid:
                cluster.save_lease(lease)
                return JSONResponse({"ok": True, "need_yield": True, "reclaim": True, "active_holder": runtime.node_name})
            if (
                not cluster.is_primary(runtime.node_name)
                or not runtime.has_session()
                or (now - reclaim_at) > cluster.LEASE_TTL
                or now < reclaim_at
            ):
                lease["reclaim_at"] = 0.0

        # If this node currently has Jarvis running and a peer starts heartbeating without yielding first,
        # tell the caller `need_yield` so it safely disconnects, yields us, and pulls state via acquire_before_start().
        if runtime.is_jarvis_running() and holder != runtime.node_name:
            cluster.save_lease(lease)
            return JSONResponse({"ok": True, "need_yield": True, "active_holder": runtime.node_name})

        # If a higher-priority node was NOT running here and lease isn't held by lower priority, accept holder.
        if holder_tier <= my_tier or not runtime.is_jarvis_running():
            lease["active_holder"] = holder
            lease["yield_until"] = 0.0
        cluster.save_lease(lease)
        return JSONResponse({"ok": True, "need_yield": False, "active_holder": lease["active_holder"]})

    state_lock = asyncio.Lock()      # one state at a time: two at once shared temp files and could land in the wrong order

    async def _state_body(request: Request) -> bytes | JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        holder = (request.headers.get("X-Cluster-Holder") or "").lower()
        if runtime.is_jarvis_running() and holder != runtime.node_name:
            return JSONResponse({"ok": False, "error": "standby_active_yield_first"}, status_code=409)
        try:
            return await request.body()
        except ClientDisconnect:
            return JSONResponse({"ok": False, "error": "client_disconnected"}, status_code=499)

    async def _state_applied(request: Request, meta: dict) -> JSONResponse:
        holder = (request.headers.get("X-Cluster-Holder") or "").lower()
        await asyncio.to_thread(accounts.apply_if_needed)
        lease = cluster.load_lease()
        if holder:
            lease["last_seen"][holder] = runtime.now()
            lease["active_holder"] = holder
        lease["state_seq"] = max(int(lease.get("state_seq") or 0), int(meta.get("seq") or 0))
        lease["state_ts"] = max(float(lease.get("state_ts") or 0.0), float(meta.get("ts") or 0.0))
        cluster.save_lease(lease)
        return JSONResponse({"ok": True, "applied": True, "seq": lease["state_seq"]})

    async def cluster_sync(request: Request) -> JSONResponse:
        blob = await _state_body(request)
        if isinstance(blob, JSONResponse):
            return blob
        if not blob:
            return JSONResponse({"ok": True, "skipped": True})
        async with state_lock:
            return await _state_applied(request, await asyncio.to_thread(state_sync.unpack_state, blob))

    async def cluster_sync_plan(request: Request) -> JSONResponse:
        """What the holder's state consists of: answers the pieces missing here, or puts the state in place."""
        body = await _state_body(request)
        if isinstance(body, JSONResponse):
            return body
        plan = json.loads(gzip.decompress(body))
        async with state_lock:
            missing, meta = await asyncio.to_thread(state_sync.apply_plan, plan)
            if missing:
                return JSONResponse({"ok": True, "missing": missing})
            return await _state_applied(request, meta)

    async def cluster_sync_blocks(request: Request) -> JSONResponse:
        body = await _state_body(request)
        if isinstance(body, JSONResponse):
            return body
        async with state_lock:
            return JSONResponse({"ok": True, "stored": await asyncio.to_thread(state_sync.store_blocks, body)})

    async def cluster_yield(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        body = await request.json()
        requester = str(body.get("requester") or "").lower()
        lease = cluster.load_lease()
        was_running = runtime.is_jarvis_running()
        my_tier = cluster.tier_of(runtime.node_name)
        req_tier = cluster.tier_of(requester) if requester in cluster.tier_order() else 0
        if was_running and req_tier and req_tier > my_tier and not body.get("force"):
            return JSONResponse(
                {"ok": False, "error": "higher_priority_active", "primary": cluster.primary_node()},
                status_code=409,
            )
        was_active = was_running or lease.get("active_holder") == runtime.node_name
        if was_running:
            await asyncio.to_thread(runtime.stop_jarvis)
        now = runtime.now()
        lease["yield_until"] = now + cluster.YIELD_HOLD
        if requester:
            lease["active_holder"] = requester
            lease["last_seen"][requester] = now
        if was_active:
            lease["server_authored_ts"] = max(float(lease.get("server_authored_ts") or 0.0), now)
        cluster.save_lease(lease)
        return JSONResponse({
            "ok": True,
            "was_active": was_active,
            "state_seq": lease.get("state_seq", 0),
            "state_ts": lease.get("state_ts", 0.0),
            "server_authored_ts": lease.get("server_authored_ts", 0.0),
        })

    async def cluster_state(request: Request) -> Response:
        if not _auth_ok(request):
            return _unauthorized()
        lease = cluster.load_lease()
        blob, _ = await asyncio.to_thread(
            state_sync.pack_state,
            cluster.NODE_NAME,
            cluster.tier_of(),
            seq=int(lease.get("state_seq") or 0),
            state_ts=float(lease.get("state_ts") or runtime.now()),
        )
        return Response(content=blob, media_type="application/gzip")

    async def cluster_files_manifest(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        files = await asyncio.to_thread(cluster.file_manifest)
        return JSONResponse({"ok": True, "files": files})

    async def cluster_files_upload(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        try:
            blob = await request.body()
        except ClientDisconnect:
            return JSONResponse({"ok": False, "error": "client_disconnected"}, status_code=499)
        count = await asyncio.to_thread(cluster.unpack_files, blob) if blob else 0
        return JSONResponse({"ok": True, "count": count})

    async def cluster_account_get(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        store = await asyncio.to_thread(accounts.export_for_cluster, runtime.is_jarvis_running())
        return JSONResponse({"ok": True, "store": store})

    async def cluster_account_post(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        body = await request.json()
        res = await asyncio.to_thread(accounts.merge_from_cluster, body.get("store") or {}, True)
        return JSONResponse({"ok": True, **res})

    async def cluster_sessions_get(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        store = await asyncio.to_thread(appserver.export_session_store)
        return JSONResponse({"ok": True, "store": store})

    async def cluster_sessions_post(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        body = await request.json()
        merged = await asyncio.to_thread(appserver.merge_sessions_from_cluster, body.get("store") or {})
        return JSONResponse({"ok": True, "count": len(appserver._extract_sessions(merged))})

    async def cluster_files_pull(request: Request) -> Response:
        if not _auth_ok(request):
            return _unauthorized()
        body = await request.json()
        relpaths = [str(x) for x in body.get("files", [])]
        chunks = await asyncio.to_thread(cluster.pack_files, relpaths, 512 * 1024 * 1024)
        return Response(content=chunks[0] if chunks else b"", media_type="application/gzip")

    def _default_restart_node_agent() -> None:
        with contextlib.suppress(Exception):
            env = dict(os.environ)
            env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
            subprocess.Popen(
                ["systemctl", "--user", "--no-block", "restart", "jarvis-node.service"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

    def _restart_would_hurt() -> bool:
        """Jarvis runs here (its safe restart restarts this agent too), or a worker would die with us: one that isn't
        in a systemd scope of its own (core/workerscope.py)."""
        return runtime.is_jarvis_running() or any(
            _entry_alive(w) and _in_our_cgroup(int(w["pid"])) for w in _load_json_dict(REMOTE_WORKERS).values())

    async def cluster_follow_dev(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        body = {}
        with contextlib.suppress(Exception):
            body = await request.json()
        folders = [str(f) for f in (body.get("folders") or []) if str(f).strip()]
        before_head = await asyncio.to_thread(codewatch.head, HERE)
        if folders:
            repos = await asyncio.to_thread(gitsync.follow_dev_folders, folders)
        else:
            repos = {"jarvis": await asyncio.to_thread(gitsync.follow_dev, HERE)}
        after_head = await asyncio.to_thread(codewatch.head, HERE)
        restart_scheduled = False
        if before_head[0] and after_head[0] and before_head[0] != after_head[0]:
            changed = await asyncio.to_thread(
                lambda: _git_cmd(HERE, "diff", "--name-only", before_head[0], after_head[0], timeout=15.0).stdout.splitlines()
            )
            need_restart = any(
                p == "scripts/node_agent.py" or p.startswith("core/") or p == "jarvis.py"
                for p in changed
            )
            if need_restart and not _restart_would_hurt():
                restart_fn = runtime.restart_node_agent or _default_restart_node_agent
                asyncio.get_running_loop().call_later(1.5, restart_fn)
                restart_scheduled = True
                log.info("follow_dev updated jarvis (%s -> %s); scheduled jarvis-node restart",
                         before_head[0][:8], after_head[0][:8])
        return JSONResponse({"ok": True, "node": runtime.node_name, "repos": repos, "restart_scheduled": restart_scheduled})

    async def cluster_safe_restart(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        ticket = ""
        with contextlib.suppress(Exception):
            body = await request.json()
            if isinstance(body, dict):
                ticket = str(body.get("ticket") or "").strip()
        res = await asyncio.to_thread(safe_restart, ticket)
        return JSONResponse(res, status_code=200 if res["ok"] else 500)

    async def cluster_claude_update(request: Request) -> JSONResponse:
        """Start a forced update of this node's Claude CLI and answer at once with the version before it
        (ticket 00b07e81); the result is in the log and in /health."""
        if not _auth_ok(request):
            return _unauthorized()
        before = await asyncio.to_thread(claudecli.version)
        # a slow node can need hours (claudecli: 1 h for `claude update`, then 4 h for the resumed download)
        threading.Thread(target=claudecli.update, args=(True,), name="claude-update-now", daemon=True).start()
        return JSONResponse({"ok": True, "node": runtime.node_name, "started": True, "before": before})

    async def workers_prepare(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        data = await request.json()
        return JSONResponse(await asyncio.to_thread(worker_prepare, data))

    async def workers_can_parallel(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        return JSONResponse(await asyncio.to_thread(worker_can_parallel, await request.json()))

    async def workers_files_put(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        return JSONResponse(await asyncio.to_thread(worker_files_put, await request.json()))

    async def workers_files_get(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        return JSONResponse(await asyncio.to_thread(worker_files_get, await request.json()))

    async def projects_guide(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        return JSONResponse(await asyncio.to_thread(project_guide_rpc, await request.json()))

    async def projects_guide_skill(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        return JSONResponse(await asyncio.to_thread(project_guide_rpc, await request.json(), True))

    async def workers_start(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        data = await request.json()
        return JSONResponse(await asyncio.to_thread(worker_start, data))

    async def workers_status(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        ref = request.path_params["ref"]
        offset = int(request.query_params.get("offset") or 0)
        return JSONResponse(await asyncio.to_thread(worker_status, ref, offset))

    async def workers_stop(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        ref = request.path_params["ref"]
        body = {}
        with contextlib.suppress(Exception):
            body = await request.json()
        return JSONResponse(await asyncio.to_thread(worker_cleanup, ref, bool(body.get("remove_worktrees", True)), True,
                                                    int(body.get("pid") or 0), bool(body.get("park"))))

    async def workers_cleanup(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        ref = request.path_params["ref"]
        body = {}
        with contextlib.suppress(Exception):
            body = await request.json()
        return JSONResponse(await asyncio.to_thread(worker_cleanup, ref, bool(body.get("remove_worktrees", True)), False,
                                                    int(body.get("pid") or 0), bool(body.get("park"))))

    async def workers_shot(request: Request) -> Response:
        if not _auth_ok(request):
            return _unauthorized()
        ref = request.path_params["ref"]
        name = request.path_params["name"]
        raw = await asyncio.to_thread(worker_shot_bytes, ref, name)
        if raw is None:
            return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
        return Response(content=raw, media_type="image/png")

    async def services_start(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        data = await request.json()
        info = await asyncio.to_thread(
            host_service.start_service,
            str(data.get("slug") or ""),
            cwd=str(data.get("cwd") or ""),
            cmd=str(data.get("cmd") or ""),
            port=data.get("port"),
            health_path=str(data.get("health_path") or "/health"),
            continuous=bool(data.get("continuous", True)),
            description=str(data.get("description") or ""),
            project=str(data.get("project") or ""),
            env=data.get("env"),
            public=bool(data.get("public", False)),
        )
        return JSONResponse({"ok": True, "service": info})

    async def services_stop(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        data = await request.json()
        res = await asyncio.to_thread(
            host_service.stop_service,
            str(data.get("slug") or ""),
            remove=bool(data.get("remove", False)),
        )
        return JSONResponse(res)

    async def services_list(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        items = await asyncio.to_thread(host_service.list_services)
        return JSONResponse({"ok": True, "node": runtime.node_name, "services": items})

    async def theater_preview_route(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        data = await request.json()
        try:
            res = await asyncio.to_thread(theater_preview_action, data)
            status_code = 200 if res.get("ok", True) else 400
            return JSONResponse(res, status_code=status_code)
        except Exception as e:
            return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=500)

    async def mac_poll(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        have = {h for h in (request.query_params.get("have") or "").split(",") if h}
        wait = min(float(request.query_params.get("wait") or maclink.POLL_WAIT), 60.0)
        return JSONResponse({"ok": True, "jobs": await mac_queue.poll(have, wait)})

    async def mac_result(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        body = await request.json()
        return JSONResponse({"ok": True, "taken": mac_queue.result(str(body.get("id") or ""), body.get("result") or {})})

    async def mac_call(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        body = await request.json()
        timeout = max(1.0, min(float(body.get("timeout") or 60), 6 * 3600.0))
        return JSONResponse(await mac_queue.call(str(body.get("op") or ""), body.get("args") or {}, timeout))

    async def mac_status(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        return JSONResponse(mac_queue.status())

    async def relay_outbox(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        return JSONResponse(await asyncio.to_thread(outbox.accept_relayed, await request.json()))

    async def relay_outbox_result(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        res = outbox.result_of(str((await request.json()).get("name") or ""))
        return JSONResponse({"ok": True, "done": res is not None, "result": res})

    async def relay_board(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        body = await request.json()
        argv = [str(a) for a in body.get("argv") or []]
        return JSONResponse(await asyncio.to_thread(run_board_cli, argv, str(body.get("stdin") or "")))

    async def relay_app_release(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        return JSONResponse(await asyncio.to_thread(publish_relayed, await request.json()))

    async def relay_ask(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        body = await request.json()
        return JSONResponse(await asyncio.to_thread(relayed_ask, body))

    async def _supervisor_bg():
        last_summary = 0.0
        next_sweep = 0.0
        while True:
            if time.monotonic() >= next_sweep:
                next_sweep = time.monotonic() + SWEEP_EVERY
                try:
                    await asyncio.to_thread(drop_gone_workers)
                except Exception:
                    log.exception("dropping gone workers failed")
            try:
                action = await supervisor_tick(runtime)
                now = runtime.now()
                if now - last_summary >= 900:
                    lease = cluster.load_lease()
                    seen = lease.get("last_seen", {})
                    ages = " ".join(f"{n}={now - float(seen[n]):.0f}s" if seen.get(n) else f"{n}=never"
                                    for n in cluster.tier_order() if n != runtime.node_name)
                    log.info(
                        "supervisor heartbeat summary: node=%s primary=%s action=%s holder=%s ages[%s] seq=%s",
                        runtime.node_name, cluster.primary_node(), action, lease.get("active_holder", ""), ages,
                        lease.get("state_seq", 0),
                    )
                    last_summary = now
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("supervisor tick failed")
            await asyncio.sleep(SUPERVISOR_TICK)

    bg_task: list[asyncio.Task] = []

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        await asyncio.to_thread(folderlinks.ensure)   # ticket cefc5569
        bg_task.append(asyncio.create_task(_supervisor_bg(), name="failover-supervisor"))
        bg_task.append(asyncio.create_task(codewatch.reload_when_new_code(
            _restart_would_hurt, stop=runtime.restart_node_agent or _default_restart_node_agent,
            runtime=(*codewatch.RUNTIME, "scripts/node_agent.py")), name="reload-new-code"))
        try:
            yield
        finally:
            for t in bg_task:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t

    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/status", status, methods=["GET"]),
            Route("/ask", ask, methods=["POST"]),
            Route("/cluster/status", cluster_status, methods=["GET"]),
            Route("/cluster/heartbeat", cluster_heartbeat, methods=["POST"]),
            Route("/cluster/sync", cluster_sync, methods=["POST"]),
            Route("/cluster/sync/plan", cluster_sync_plan, methods=["POST"]),
            Route("/cluster/sync/blocks", cluster_sync_blocks, methods=["POST"]),
            Route("/cluster/account", cluster_account_get, methods=["GET"]),
            Route("/cluster/account", cluster_account_post, methods=["POST"]),
            Route("/cluster/sessions", cluster_sessions_get, methods=["GET"]),
            Route("/cluster/sessions", cluster_sessions_post, methods=["POST"]),
            Route("/cluster/yield", cluster_yield, methods=["POST"]),
            Route("/cluster/state", cluster_state, methods=["GET"]),
            Route("/cluster/files/manifest", cluster_files_manifest, methods=["GET"]),
            Route("/cluster/files/upload", cluster_files_upload, methods=["POST"]),
            Route("/cluster/files/pull", cluster_files_pull, methods=["POST"]),
            Route("/cluster/follow_dev", cluster_follow_dev, methods=["POST"]),
            Route("/cluster/safe_restart", cluster_safe_restart, methods=["POST"]),
            Route("/cluster/claude_update", cluster_claude_update, methods=["POST"]),
            Route("/workers/prepare", workers_prepare, methods=["POST"]),
            Route("/workers/can_parallel", workers_can_parallel, methods=["POST"]),
            Route("/workers/files/put", workers_files_put, methods=["POST"]),
            Route("/workers/files/get", workers_files_get, methods=["POST"]),
            Route("/projects/guide", projects_guide, methods=["POST"]),
            Route("/projects/guide/skill", projects_guide_skill, methods=["POST"]),
            Route("/workers/start", workers_start, methods=["POST"]),
            Route("/workers/status/{ref}", workers_status, methods=["GET"]),
            Route("/workers/stop/{ref}", workers_stop, methods=["POST"]),
            Route("/workers/cleanup/{ref}", workers_cleanup, methods=["POST"]),
            Route("/workers/shot/{ref}/{name}", workers_shot, methods=["GET"]),
            Route("/services/start", services_start, methods=["POST"]),
            Route("/services/stop", services_stop, methods=["POST"]),
            Route("/services/list", services_list, methods=["GET"]),
            Route("/theater/preview", theater_preview_route, methods=["POST"]),
            Route("/mac/poll", mac_poll, methods=["GET"]),
            Route("/mac/result", mac_result, methods=["POST"]),
            Route("/mac/call", mac_call, methods=["POST"]),
            Route("/mac/status", mac_status, methods=["GET"]),
            Route("/relay/outbox", relay_outbox, methods=["POST"]),
            Route("/relay/outbox/result", relay_outbox_result, methods=["POST"]),
            Route("/relay/board", relay_board, methods=["POST"]),
            Route("/relay/ask", relay_ask, methods=["POST"]),
            Route("/relay/app_release", relay_app_release, methods=["POST"]),
        ],
        lifespan=lifespan,
    )


def theater_preview_action(data: dict) -> dict:
    """Run Theater Tailscale preview start/status/stop on the host (outside snap confinement)."""
    action = str(data.get("action") or "").strip().lower()
    if action == "start":
        bdir = Path(str(data["backend_dir"])) if data.get("backend_dir") else None
        fdir = Path(str(data["frontend_dir"])) if data.get("frontend_dir") else None
        return theater_preview.start_preview(
            backend_dir=bdir,
            frontend_dir=fdir,
            backend_port=data.get("backend_port"),
            frontend_port=data.get("frontend_port"),
            bind_ip=data.get("bind_ip"),
            rebuild=bool(data.get("rebuild", False)),
            seed=True if data.get("seed") is None else bool(data.get("seed")),
        )
    if action == "status":
        return theater_preview.status_preview()
    if action == "stop":
        return theater_preview.stop_preview(remove_volume=bool(data.get("remove_volume", False)))
    return {"ok": False, "error": f"unknown theater preview action: {action}"}


async def rpc_cli(method: str, path: str, body_raw: bytes) -> dict:
    """In-process dispatcher for SSH fallback (`python scripts/node_agent.py --rpc METHOD PATH`)."""
    parsed = urllib.parse.urlparse(path)
    p = parsed.path
    qs = urllib.parse.parse_qs(parsed.query)
    data = json.loads(body_raw.decode()) if body_raw.strip() else {}

    if p == "/health":
        lease = cluster.load_lease()
        return {"ok": True, "node": NODE_NAME, "tier": cluster.tier_of(), "jarvis_running": _local_jarvis_running(), "session_ready": _local_session_exists(), "active_holder": lease.get("active_holder", "")}
    if p == "/status":
        return await collect_telemetry()
    if p == "/ask" and method == "POST":
        return await answer_question(str(data.get("question") or ""))
    if p == "/projects/guide" and method == "POST":
        return await asyncio.to_thread(project_guide_rpc, data)
    if p == "/projects/guide/skill" and method == "POST":
        return await asyncio.to_thread(project_guide_rpc, data, True)
    if p == "/workers/can_parallel" and method == "POST":
        return await asyncio.to_thread(worker_can_parallel, data)
    if p == "/workers/prepare" and method == "POST":
        return await asyncio.to_thread(worker_prepare, data)
    if p == "/workers/files/put" and method == "POST":
        return await asyncio.to_thread(worker_files_put, data)
    if p == "/workers/files/get" and method == "POST":
        return await asyncio.to_thread(worker_files_get, data)
    if p == "/workers/start" and method == "POST":
        return await asyncio.to_thread(worker_start, data)
    if p.startswith("/workers/status/") and method == "GET":
        ref = p.removeprefix("/workers/status/")
        offset = int((qs.get("offset") or ["0"])[0])
        return await asyncio.to_thread(worker_status, ref, offset)
    if p.startswith("/workers/stop/") and method == "POST":
        ref = p.removeprefix("/workers/stop/")
        return await asyncio.to_thread(worker_cleanup, ref, bool(data.get("remove_worktrees", True)), True,
                                       int(data.get("pid") or 0), bool(data.get("park")))
    if p.startswith("/workers/cleanup/") and method == "POST":
        ref = p.removeprefix("/workers/cleanup/")
        return await asyncio.to_thread(worker_cleanup, ref, bool(data.get("remove_worktrees", True)), False,
                                       int(data.get("pid") or 0), bool(data.get("park")))
    if p.startswith("/workers/shot/") and method == "GET":
        rest = p.removeprefix("/workers/shot/")
        ref, _, name = rest.partition("/")
        raw = await asyncio.to_thread(worker_shot_bytes, ref, name)
        if raw is None:
            return {"ok": False, "error": "not found"}
        return {"ok": True, "b64": base64.b64encode(raw).decode()}
    if p == "/services/start" and method == "POST":
        info = await asyncio.to_thread(
            host_service.start_service,
            str(data.get("slug") or ""),
            cwd=str(data.get("cwd") or ""),
            cmd=str(data.get("cmd") or ""),
            port=data.get("port"),
            health_path=str(data.get("health_path") or "/health"),
            continuous=bool(data.get("continuous", True)),
            description=str(data.get("description") or ""),
            project=str(data.get("project") or ""),
            env=data.get("env"),
            public=bool(data.get("public", False)),
        )
        return {"ok": True, "service": info}
    if p == "/services/stop" and method == "POST":
        return await asyncio.to_thread(host_service.stop_service, str(data.get("slug") or ""), remove=bool(data.get("remove", False)))
    if p == "/services/list" and method == "GET":
        return {"ok": True, "node": NODE_NAME, "services": await asyncio.to_thread(host_service.list_services)}
    if p == "/theater/preview" and method == "POST":
        return await asyncio.to_thread(theater_preview_action, data)
    return {"ok": False, "error": f"unsupported rpc: {method} {p}"}


def main() -> None:
    accounts.apply_claude_token()   # the shared Claude login for every `claude` this agent starts
    if len(sys.argv) >= 4 and sys.argv[1] == "--rpc":
        method, path = sys.argv[2].upper(), sys.argv[3]
        raw = sys.stdin.buffer.read() if not sys.stdin.isatty() else b""
        res = asyncio.run(rpc_cli(method, path, raw))
        print(json.dumps(res))
        return
    claudecli.keep_current()
    log.info("starting node_agent on %s:%s (node=%s, tier=%s)", HOST, PORT, NODE_NAME, cluster.tier_of())
    app = build_app()
    uvicorn.run(
        app,
        host=HOST,
        port=PORT,
        log_level="warning",
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT,
    )


if __name__ == "__main__":
    main()
