"""Always-on Node Agent + 3-tier failover supervisor for Andijon / Namangan.

Runs on 127.0.0.1:8780 behind Cloudflare Tunnel (`node-<name>.sanjarbek17.uz`),
independent of the standby `jarvis.service` daemon:
  - `GET  /health`                 unauthenticated node liveness check
  - `GET  /status`                 authenticated host/service telemetry
  - `POST /ask`                    read-only AI Q&A over live node state (used by `ask_server` tool)
  - `GET  /cluster/status`         current lease & jarvis daemon state
  - `POST /cluster/heartbeat`      receive active node heartbeat (detects split-brain via need_yield)
  - `POST /cluster/sync`           receive incremental var/ state archive
  - `POST /cluster/yield`          stop local Jarvis cleanly & checkpoint SQLite for failback
  - `GET  /cluster/state`          export local var/ state archive for returning higher-tier node
  - `GET  /cluster/files/manifest` bucket file inventory (app_files, app_images, inbox, expense_files)
  - `POST /cluster/files/upload`   receive bucket tar.gz chunk
  - `POST /cluster/files/pull`     stream requested bucket files back to recovering node

Also runs a background failover supervisor that promotes this host when all higher-priority
tiers have missed their leases and internet is confirmed reachable.
"""
import asyncio
import contextlib
import json
import logging
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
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

load_dotenv(HERE / ".env")

from core import accounts, cluster  # noqa: E402
from core.config import NODE_NAME, SESSION, STATE  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(message)s",
)
log = logging.getLogger("jarvis.node_agent")

PORT = int(os.environ.get("JARVIS_NODE_PORT", "8780"))
HOST = os.environ.get("JARVIS_NODE_HOST", "127.0.0.1")
BOOT_GRACE = int(os.environ.get("JARVIS_BOOT_GRACE", "90"))
NAMANGAN_EXTRA_WAIT = int(os.environ.get("JARVIS_TIER3_EXTRA_WAIT", "45"))
SUPERVISOR_TICK = 10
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

    def __post_init__(self) -> None:
        if self.fetch_peer_status is None:
            self.fetch_peer_status = self._default_fetch_peer_status
        if self.yield_and_pull_peer is None:
            self.yield_and_pull_peer = self._default_yield_and_pull

    async def _default_fetch_peer_status(self, url: str) -> dict | None:
        import httpx

        try:
            async with httpx.AsyncClient() as client:
                r = await client.get(f"{url}/cluster/status", headers=cluster.auth_headers(), timeout=8.0)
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
                yr = await client.post(
                    f"{url}/cluster/yield",
                    json={"requester": self.node_name, "tier": cluster.tier_of(self.node_name)},
                    headers=headers,
                    timeout=30.0,
                )
                yr.raise_for_status()
                sr = await client.get(f"{url}/cluster/state", headers=headers, timeout=cluster.SYNC_TIMEOUT)
                sr.raise_for_status()
                await asyncio.to_thread(cluster.unpack_state, sr.content)
                await cluster.pull_files_from(client, url, headers)
            return True
        except Exception as e:
            log.warning("yield/pull from %s failed: %s", url, e)
            return False


async def supervisor_tick(ops: ClusterOps) -> str:
    """Single failover decision pass. Returns action taken for observability/tests."""
    node = ops.node_name.lower()
    if node == "mac":
        return "primary-noop"

    lease = cluster.load_lease()
    now = ops.now()

    if ops.is_jarvis_running():
        lease["active_holder"] = node
        lease["server_authored_ts"] = max(float(lease.get("server_authored_ts") or 0.0), now)
        cluster.save_lease(lease)
        return "holding-active"

    if now < float(lease.get("yield_until") or 0.0):
        return "yield-cooldown"

    last_seen = lease.get("last_seen", {})
    mac_seen = float(last_seen.get("mac") or 0.0)
    andijon_seen = float(last_seen.get("andijon") or 0.0)
    urls = cluster.node_urls()

    if node == "andijon":
        if mac_seen == 0.0 and (now - ops.started_at) < BOOT_GRACE:
            return "boot-grace"
        if mac_seen > 0.0 and (now - mac_seen) <= cluster.LEASE_TTL:
            return "mac-healthy"

        if not await ops.check_internet():
            return "no-internet"
        if not ops.has_session():
            log.warning("cannot promote %s: Telethon session %s.session missing (run scripts/mint_node_sessions.py from Mac)", node, SESSION)
            return "missing-session"

        # Before promoting Andijon, ask Namangan if it knows Mac is alive or holds newer state
        nam_url = urls.get("namangan", "")
        if nam_url:
            st = await ops.fetch_peer_status(nam_url)
            if st:
                mac_age = (st.get("ages") or {}).get("mac")
                if mac_age is not None and mac_age <= cluster.LEASE_TTL:
                    return "mac-healthy-on-peer"
                if st.get("jarvis_running") or st.get("active_holder") == "namangan":
                    log.info("andijon reclaiming active duty from namangan")
                    await ops.yield_and_pull_peer(nam_url)

        log.warning("promoting %s -> starting jarvis.service (mac expired)", node)
        if ops.start_jarvis():
            lease = cluster.load_lease()
            lease["active_holder"] = node
            lease["last_seen"][node] = now
            lease["server_authored_ts"] = now
            cluster.save_lease(lease)
            return "promoted"
        return "start-failed"

    if node == "namangan":
        if mac_seen == 0.0 and andijon_seen == 0.0 and (now - ops.started_at) < BOOT_GRACE:
            return "boot-grace"
        if mac_seen > 0.0 and (now - mac_seen) <= (cluster.LEASE_TTL + NAMANGAN_EXTRA_WAIT):
            return "wait-tier1"
        if andijon_seen > 0.0 and (now - andijon_seen) <= cluster.LEASE_TTL:
            return "andijon-healthy"

        # Probe Andijon directly before promoting Tier 3 so we never race with Tier 2
        and_url = urls.get("andijon", "")
        if and_url:
            st = await ops.fetch_peer_status(and_url)
            if st:
                ages = st.get("ages") or {}
                mac_age = ages.get("mac")
                if mac_age is not None and mac_age <= (cluster.LEASE_TTL + NAMANGAN_EXTRA_WAIT):
                    return "wait-tier1-peer"
                if st.get("jarvis_running") or st.get("active_holder") == "andijon":
                    return "andijon-active-on-peer"
                if now >= float(st.get("yield_until") or 0.0):
                    # Andijon node agent is healthy and eligible to promote itself; give it another window
                    if (now - ops.started_at) < (BOOT_GRACE + cluster.LEASE_TTL + NAMANGAN_EXTRA_WAIT):
                        return "defer-to-tier2"

        if not await ops.check_internet():
            return "no-internet"
        if not ops.has_session():
            log.warning("cannot promote %s: Telethon session %s.session missing (run scripts/mint_node_sessions.py from Mac)", node, SESSION)
            return "missing-session"

        log.warning("promoting %s -> starting jarvis.service (mac + andijon unavailable)", node)
        if ops.start_jarvis():
            lease = cluster.load_lease()
            lease["active_holder"] = node
            lease["last_seen"][node] = now
            lease["server_authored_ts"] = now
            cluster.save_lease(lease)
            return "promoted"
        return "start-failed"

    return "unknown-node"


def _unauthorized() -> JSONResponse:
    return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)


def _auth_ok(request: Request) -> bool:
    return cluster.verify_bearer(request.headers.get("authorization", ""))


def build_app(ops: ClusterOps | None = None) -> Starlette:
    """Create Starlette HTTP app for the Node Agent."""
    runtime = ops or ClusterOps()

    async def health(request: Request) -> JSONResponse:
        lease = cluster.load_lease()
        return JSONResponse({
            "ok": True,
            "node": runtime.node_name,
            "tier": cluster.tier_of(runtime.node_name),
            "jarvis_running": runtime.is_jarvis_running(),
            "session_ready": runtime.has_session(),
            "active_holder": lease.get("active_holder", ""),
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

        if holder in lease["last_seen"]:
            lease["last_seen"][holder] = now
        elif holder:
            lease["last_seen"][holder] = now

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

    async def cluster_sync(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        holder = (request.headers.get("X-Cluster-Holder") or "").lower()
        if runtime.is_jarvis_running() and holder != runtime.node_name:
            return JSONResponse({"ok": False, "error": "standby_active_yield_first"}, status_code=409)
        try:
            blob = await request.body()
        except ClientDisconnect:
            return JSONResponse({"ok": False, "error": "client_disconnected"}, status_code=499)
        if not blob:
            return JSONResponse({"ok": True, "skipped": True})
        meta = await asyncio.to_thread(cluster.unpack_state, blob)
        await asyncio.to_thread(accounts.apply_if_needed)
        lease = cluster.load_lease()
        if holder:
            lease["last_seen"][holder] = runtime.now()
            lease["active_holder"] = holder
        lease["state_seq"] = max(int(lease.get("state_seq") or 0), int(meta.get("seq") or 0))
        lease["state_ts"] = max(float(lease.get("state_ts") or 0.0), float(meta.get("ts") or 0.0))
        cluster.save_lease(lease)
        return JSONResponse({"ok": True, "seq": lease["state_seq"]})

    async def cluster_yield(request: Request) -> JSONResponse:
        if not _auth_ok(request):
            return _unauthorized()
        body = await request.json()
        requester = str(body.get("requester") or "").lower()
        lease = cluster.load_lease()
        was_running = runtime.is_jarvis_running()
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
            cluster.pack_state,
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

    async def cluster_files_pull(request: Request) -> Response:
        if not _auth_ok(request):
            return _unauthorized()
        body = await request.json()
        relpaths = [str(x) for x in body.get("files", [])]
        chunks = await asyncio.to_thread(cluster.pack_files, relpaths, 512 * 1024 * 1024)
        return Response(content=chunks[0] if chunks else b"", media_type="application/gzip")

    async def _supervisor_bg():
        last_summary = 0.0
        while True:
            try:
                action = await supervisor_tick(runtime)
                now = runtime.now()
                if now - last_summary >= 900:
                    lease = cluster.load_lease()
                    mac_seen = float(lease.get("last_seen", {}).get("mac") or 0.0)
                    mac_age = f"{now - mac_seen:.0f}s" if mac_seen else "never"
                    log.info(
                        "supervisor heartbeat summary: node=%s action=%s holder=%s mac_age=%s seq=%s",
                        runtime.node_name, action, lease.get("active_holder", ""), mac_age, lease.get("state_seq", 0),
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
        bg_task.append(asyncio.create_task(_supervisor_bg(), name="failover-supervisor"))
        try:
            yield
        finally:
            for t in bg_task:
                t.cancel()

    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/status", status, methods=["GET"]),
            Route("/ask", ask, methods=["POST"]),
            Route("/cluster/status", cluster_status, methods=["GET"]),
            Route("/cluster/heartbeat", cluster_heartbeat, methods=["POST"]),
            Route("/cluster/sync", cluster_sync, methods=["POST"]),
            Route("/cluster/account", cluster_account_get, methods=["GET"]),
            Route("/cluster/account", cluster_account_post, methods=["POST"]),
            Route("/cluster/yield", cluster_yield, methods=["POST"]),
            Route("/cluster/state", cluster_state, methods=["GET"]),
            Route("/cluster/files/manifest", cluster_files_manifest, methods=["GET"]),
            Route("/cluster/files/upload", cluster_files_upload, methods=["POST"]),
            Route("/cluster/files/pull", cluster_files_pull, methods=["POST"]),
        ],
        lifespan=lifespan,
    )


def main() -> None:
    log.info("starting node_agent on %s:%s (node=%s, tier=%s)", HOST, PORT, NODE_NAME, cluster.tier_of())
    app = build_app()
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
