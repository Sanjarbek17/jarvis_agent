"""Multi-node Jarvis failover cluster, state sync, and server query client.

Priority order (tier_order()): the enabled servers of config/nodes.json in file order (JARVIS_CLUSTER_NODES can
override the list; without either: namangan, andijon), with JARVIS_PRIMARY (same in every node's .env) moved to
the front and the Mac always last. A node with "failover": false in nodes.json stays a normal server but is left
out of the order (it never takes over Jarvis). The git-tracked config/failover.json (reaches every node, unlike
nodes.json) has "skip": [servers left out, same effect] and "second": server placed right after the primary.
"second" applies to every list; "skip" only to the nodes.json list (JARVIS_CLUSTER_NODES is an explicit override
and is used as written). Since ticket 3064ef92 the Madaniyat theatre
servers are nodes too. With the current failover.json (skip madaniyat, second operetta), JARVIS_PRIMARY=satira:
satira -> operetta -> milliy -> gardtuz -> yoshlar -> namangan -> andijon -> mac.
JARVIS_PRIMARY=mac puts the Mac first.

Split-brain prevention:
  - Only one node holds the active lease at a time.
  - Standby servers only promote (node_agent supervisor) when every higher-priority node's heartbeat
    expired (> LEASE_TTL) AND the server itself confirms internet reachability (api.telegram.org) and then
    still finds nobody active. If none of 3+ peers answers, it is the one that's cut off: it doesn't start.
    The Mac has no node agent: as a standby its Jarvis waits in wait_while_standby() instead.
  - Before a node starts Jarvis, acquire_before_start() waits for internet, tells any running lower
    node to /cluster/yield (stopping its Jarvis + app tunnel cleanly), and pulls the newest var/ state.
  - The active node heartbeats and syncs state to every other server. A higher-priority server that comes
    back while a node it can't reach (the Mac) holds Jarvis answers its heartbeats with need_yield+reclaim:
    the holder hands its state back (hand_back()) and stops.
  - If a cut-off standby starts anyway, the higher-priority holder keeps running and the standby stops (each
    answers the other's heartbeat with need_yield; the holder obeys it only after being cut off itself).
  - While running, heartbeat_loop() monitors wall-clock jumps (laptop sleep): if wake detects the
    lease window may have expired or a peer reports another active holder, it triggers shutdown so
    the supervisor cleanly runs failback via acquire_before_start().
"""
import asyncio
import contextlib
import gzip
import hashlib
import hmac
import io
import json
import logging
import os
import re
import sqlite3
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Awaitable, Callable, Iterator

import httpx

from . import config
from .config import HERE, IS_MAC, NODE_NAME, STATE, node_ssh_host
from .paths import VAR

log = logging.getLogger("jarvis.cluster")

DEFAULT_ORDER = ("namangan", "andijon", "mac")
MAC_PRIMARY_ORDER = ("mac", "andijon", "namangan")


FAILOVER_FILE = HERE / "config" / "failover.json"


def _failover_rules() -> tuple[tuple[str, ...], str]:
    """(servers left out of the order, server placed right after the primary) from the git-tracked
    config/failover.json: unlike nodes.json (synced from whoever holds Jarvis) it reaches every node through git,
    so all nodes agree on the order. Ticket a71cbfbf."""
    try:
        raw = json.loads(FAILOVER_FILE.read_text())
        skip = tuple(str(x).strip().lower() for x in raw.get("skip", []))
        return skip, str(raw.get("second") or "").strip().lower()
    except (OSError, ValueError, AttributeError):
        return (), ""


def _enabled_servers() -> dict[str, dict]:
    """Enabled non-Mac servers in config.NODES (call config.reload_nodes() first); the one place that decides it."""
    return {k: v for k, v in config.NODES.items() if v.get("enabled", True) and k != "mac"}


def _configured_servers(skip: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Server list: JARVIS_CLUSTER_NODES as written, else nodes.json without the `skip` names, else the default."""
    if raw := os.environ.get("JARVIS_CLUSTER_NODES", "").strip():
        items = tuple(x.strip().lower() for x in raw.split(",") if x.strip() and x.strip().lower() != "mac")
        if items:
            return items
    config.reload_nodes()
    if config.NODES:
        enabled = tuple(k for k, v in _enabled_servers().items() if v.get("failover", True) and k not in skip)
        if enabled:
            return enabled
    return ("namangan", "andijon")


def tier_order() -> tuple[str, ...]:
    """Priority order of the nodes, best first (defaults to namangan, andijon, mac or config/nodes.json order).
    JARVIS_PRIMARY (same value in every node's .env) picks the node that normally runs Jarvis;
    a server primary keeps the Mac last (it sleeps and has the least RAM), while JARVIS_PRIMARY=mac
    restores Mac-first."""
    skip, second = _failover_rules()
    servers = _configured_servers(skip)
    primary = os.environ.get("JARVIS_PRIMARY", "").strip().lower()
    if primary == "mac":
        if servers == ("namangan", "andijon"):
            return MAC_PRIMARY_ORDER
        return ("mac", *servers)
    if primary not in servers:
        return (*servers, "mac")
    rest = [n for n in servers if n != primary]
    if second in rest:
        rest.remove(second)
        rest.insert(0, second)
    return (primary, *rest, "mac")


def primary_node() -> str:
    return tier_order()[0]


def is_primary(node: str | None = None) -> bool:
    return (node or NODE_NAME).lower() == primary_node()


RESTART_REASON = VAR / "restart_reason"


def note_restart_reason(reason: str, path: Path | None = None) -> None:
    """Whoever stops Jarvis on purpose leaves the why here; the next start says it in 'Jarvis is back on X'."""
    with contextlib.suppress(OSError):
        p = path or RESTART_REASON
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(reason.strip()[:200])


def take_restart_reason(path: Path | None = None) -> str:
    """The reason noted before the last stop (and forget it); '' when nobody noted one (a crash, a kill)."""
    p = path or RESTART_REASON
    try:
        text = p.read_text().strip()
        p.unlink()
    except OSError:
        return ""
    return text


LAST_START = VAR / "last_started_commit"


NOTE_TRAILER = "Restart-note:"


def changes_since_last_start(repo: Path | None = None, path: Path | None = None) -> tuple[list[str], int]:
    """What was committed since the previous start, as (plain notes, commits without a note), and remember this
    start's commit. A plain note is the `Restart-note: <what is different for Sanjar>` line the worker writes in the
    commit message when it finishes a change; a commit titled for engineers is never quoted. ([], 0) when unknown."""
    import subprocess
    from .config import HERE
    repo, p = repo or HERE, path or LAST_START
    try:
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                              timeout=15).stdout.strip()
        old = p.read_text().strip() if p.exists() else ""
        if head:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(head)
        if not head or not old or old == head:
            return [], 0
        out = subprocess.run(["git", "-C", str(repo), "log", "--no-merges", "--format=%B%x00", f"{old}..{head}"],
                             capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return [], 0
    notes: list[str] = []
    unnoted = 0
    for msg in out.split("\0"):
        if not msg.strip():
            continue
        lines = [ln.strip()[len(NOTE_TRAILER):].strip() for ln in msg.splitlines()
                 if ln.strip().lower().startswith(NOTE_TRAILER.lower())]
        note = (lines[0] if lines else "").rstrip(". ")[:140]
        if not note:
            unnoted += 1
        elif note not in notes:
            notes.append(note)
    return notes, unnoted


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def restart_sentence(reason: str = "", changes: tuple[list[str], int] | list[str] | None = None) -> str:
    """One plain sentence saying why Jarvis restarted. Never quotes a commit or ticket title, a file or a script
    name: only a written Restart-note, or something general and true."""
    notes, unnoted = ([], 0) if not changes else (changes, 0) if isinstance(changes, list) else changes
    if notes:
        shown = notes[:2] + ([f"{len(notes) - 2} more"] if len(notes) > 2 else [])
        extra = " and some internal fixes" if unnoted else ""
        what = "a change" if len(notes) == 1 else f"{len(notes)} changes"
        return f"I restarted to load {what}: {_join(shown)}{extra}."
    if unnoted:
        return "I restarted to load a few internal fixes."
    r = reason.lower()
    if "internet" in r or "connection" in r:
        return "I restarted because the internet connection was lost."
    if "new code" in r and "load" in r:
        return "I restarted to load updated code."
    return "I restarted on my own and I don't know why: nothing was recorded, so it may have crashed."


def startup_online_message(node: str, primary: str, recovered_from: str = "", standby_end: str = "",
                           restart_reason: str = "", changes: tuple[list[str], int] | list[str] | None = None) -> str | None:
    """Message for Sanjar when Jarvis comes up; routine standby failovers only log (ticket 62a81522)."""
    if not is_primary(node):
        log.info("failed over to %s (%s is offline%s%s)", node, primary,
                 f", {standby_end}" if standby_end else "",
                 f", state synced from {recovered_from}" if recovered_from else "")
        return None
    head = f"🟢 Jarvis is back on {node.capitalize()}"
    if recovered_from:
        head += f", with everything carried over from {recovered_from.capitalize()}"
    return f"{head}. {restart_sentence(restart_reason, changes)}"

DEFAULT_URLS: dict[str, str] = {
    "andijon": "https://node-andijon.sanjarbek17.uz",
    "namangan": "https://node-namangan.sanjarbek17.uz",
}

LEASE_TTL = int(os.environ.get("JARVIS_LEASE_TTL", "120"))
HEARTBEAT_EVERY = int(os.environ.get("JARVIS_HEARTBEAT_EVERY", "35"))
SLEEP_CHECK_EVERY = 5
YIELD_HOLD = 35
REQUEST_TIMEOUT = 15.0
SYNC_TIMEOUT = 120.0
STATE_BLOCK = 16 * 1024               # the state is compared with a peer's copy in pieces of this size
STATE_UPLOAD_BYTES = 256 * 1024       # one upload of missing pieces: gets through a slow line well within SYNC_TIMEOUT

PULL_BATCH_BYTES = 32 * 1024 * 1024    # one /cluster/files/pull answer (the sender cuts off what is over 512 MB)
APP_FILES_KEEP = 30 * 86400           # app_files older than this are deleted (appserver.save_file), so never synced

LEASE_FILE = STATE / "cluster_lease.json"
LOCAL_FILE = STATE / "cluster_local.json"

FILE_BUCKETS = ("app_files", "app_images", "inbox", "expense_files", "memory", "app_release")
FLATMATES_DIRS = (
    "flatmates_out",
    "flatmates_owner_asks",
    "flatmates_pins",
    "flatmates_edits",
    "flatmates_proofs",
    "flatmates_deletes",
)
SYNC_EXCLUDE_STATE_DIRS = set(FILE_BUCKETS) | {"answering", "mac", "hands"}
SYNC_EXCLUDE_STATE_FILES = {
    # what each node keeps about itself: the workers its node agent started, the services it hosts, the Mac's
    # standby mark. Synced, the active node's copy replaced them and lost track of those workers (ticket 757ea014).
    "remote_workers.json",
    "forget_workers.json",
    "hosted_services.json",
    "cluster_standby",
    "sessions.json",
    "mac_session.json",
    "guard.json",
    "automation_input",
    "runner_heartbeat",
    "runner_status.json",
    "workers.json",
    "cluster_lease.json",
    "cluster_local.json",
    "agy_applied.json",
    "boards.db",
    "boards.db-wal",
    "boards.db-shm",
    "board.db",
    "chat.db",
}


SYNC_EXCLUDE_SUFFIXES = (".tmp", ".lock", ".session", ".session-journal", ".session-wal", ".session-shm")


def _is_excluded_state_file(rel: Path) -> bool:
    name = rel.name
    if name.startswith(".") or any(name.endswith(sfx) for sfx in SYNC_EXCLUDE_SUFFIXES):
        return True
    return len(rel.parts) == 1 and name in SYNC_EXCLUDE_STATE_FILES


def tier_of(node: str | None = None) -> int:
    order = tier_order()
    n = (node or NODE_NAME).lower()
    return order.index(n) + 1 if n in order else 99


def cluster_token() -> str:
    return os.environ.get("JARVIS_CLUSTER_TOKEN", "").strip()


def node_urls() -> dict[str, str]:
    config.reload_nodes()
    urls = dict(DEFAULT_URLS)
    for name, info in config.NODES.items():
        if not info.get("enabled", True):
            urls.pop(name, None)
        elif u := str(info.get("url") or "").strip():
            urls[name] = u.rstrip("/")
    for name in list(urls) + list(_configured_servers(_failover_rules()[0])):
        if u := os.environ.get(f"JARVIS_{name.upper()}_URL", "").strip():
            urls[name] = u.rstrip("/")
    if raw := os.environ.get("JARVIS_NODE_URLS", "").strip():
        with contextlib.suppress(json.JSONDecodeError, TypeError):
            for k, v in json.loads(raw).items():
                if v:
                    urls[k.lower()] = str(v).rstrip("/")
    return urls


def lower_peers(node: str | None = None) -> list[tuple[str, str]]:
    """Server peers strictly lower priority than `node`."""
    my_tier = tier_of(node)
    urls = node_urls()
    return [(n, urls[n]) for n in tier_order() if tier_of(n) > my_tier and n in urls]


def higher_peers(node: str | None = None) -> list[tuple[str, str]]:
    """Server peers strictly higher priority than `node` (best first)."""
    my_tier = tier_of(node)
    urls = node_urls()
    return [(n, urls[n]) for n in tier_order() if tier_of(n) < my_tier and n in urls]


def other_peers(node: str | None = None) -> list[tuple[str, str]]:
    """Every server peer but `node`: the active node heartbeats and syncs to all of them, so a returning
    higher-priority node knows who holds Jarvis and has fresh state to take back."""
    me = (node or NODE_NAME).lower()
    urls = node_urls()
    order = tier_order()
    # servers left out of the failover order (config/failover.json "skip") still get heartbeats and syncs
    # (only those: nodes that JARVIS_CLUSTER_NODES merely left out stay out)
    config.reload_nodes()
    skip = _failover_rules()[0]
    skipped = [n for n, v in _enabled_servers().items() if (n in skip or not v.get("failover", True)) and n not in order]
    return [(n, urls[n]) for n in (*order, *skipped) if n != me and n in urls]


def auth_headers() -> dict[str, str]:
    tok = cluster_token()
    return {"Authorization": f"Bearer {tok}"} if tok else {}


def verify_bearer(auth_header: str) -> bool:
    expected = cluster_token()
    if not expected:
        return False
    prefix = "Bearer "
    if not auth_header.startswith(prefix):
        return False
    return hmac.compare_digest(auth_header[len(prefix):].strip(), expected)


def _read_json(path: Path, default: dict) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else dict(default)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return dict(default)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def default_lease() -> dict:
    last_seen = {n: 0.0 for n in dict.fromkeys([*DEFAULT_ORDER, *tier_order()])}
    return {
        "last_seen": last_seen,
        "active_holder": "",
        "state_seq": 0,
        "state_ts": 0.0,
        "server_authored_ts": 0.0,
        "yield_until": 0.0,
        "reclaim_at": 0.0,     # the primary is back and asked the (unreachable) lower holder to hand back
        "failback_since": 0.0, # primary must stay continuously online this long before reclaiming from standby
    }


def load_lease() -> dict:
    d = default_lease()
    raw = _read_json(LEASE_FILE, {})
    for k in d:
        if k in raw:
            if k == "last_seen" and isinstance(raw[k], dict):
                d["last_seen"].update(raw[k])
            else:
                d[k] = raw[k]
    return d


def save_lease(data: dict) -> None:
    _write_json(LEASE_FILE, data)


def load_local_meta() -> dict:
    return _read_json(LOCAL_FILE, {"last_active_ts": 0.0, "last_sync_sha": "", "seq": 0})


def save_local_meta(data: dict) -> None:
    _write_json(LOCAL_FILE, data)


async def check_internet(timeout: float = 4.0) -> bool:
    """True if this host can resolve DNS and reach Telegram (or public internet)."""
    for host, port in (("api.telegram.org", 443), ("one.one.one.one", 443)):
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            return True
        except Exception:
            continue
    return False


def _add_path(tar: tarfile.TarFile, src: Path, arcname: str, hasher=None) -> None:
    try:
        tar.add(src, arcname=arcname, recursive=False)
        if hasher is not None:
            hasher.update(arcname.encode() + b"\0")
            hasher.update(src.read_bytes())
    except OSError as e:
        log.warning("cluster pack skipped %s: %s", src, e)


def _state_files() -> Iterator[tuple[str, Path]]:
    """(archive name, file) of everything in the hot state; boards.db is a safe SQLite backup, gone after its turn."""
    boards_db = STATE / "boards.db"
    if boards_db.exists():
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            snap_path = Path(tmp.name)
        try:
            try:
                src_con = sqlite3.connect(f"file:{boards_db}?mode=ro", uri=True, timeout=10)
                dst_con = sqlite3.connect(snap_path)
                try:
                    src_con.backup(dst_con)
                finally:
                    dst_con.close()
                    src_con.close()
            except Exception as e:
                log.warning("cluster pack boards.db backup failed: %s", e)
            else:
                yield "state/boards.db", snap_path
        finally:
            snap_path.unlink(missing_ok=True)

    if STATE.exists():
        for root, dirs, files in os.walk(STATE):
            rel_dir = Path(root).relative_to(STATE)
            if rel_dir == Path("."):
                dirs[:] = sorted(d for d in dirs if d not in SYNC_EXCLUDE_STATE_DIRS and not d.startswith("."))
            else:
                dirs.sort()
            for fname in sorted(files):
                fpath = Path(root) / fname
                rel_item = fpath.relative_to(STATE)
                if not _is_excluded_state_file(rel_item):
                    yield str(Path("state") / rel_item), fpath

    for dname in FLATMATES_DIRS:
        dpath = VAR / dname
        if dpath.is_dir():
            for item in sorted(dpath.rglob("*")):
                if item.is_file() and not item.name.endswith(".tmp"):
                    yield str(Path("var") / dname / item.relative_to(dpath)), item

    for cfg_name in ("projects.json", "rules.md", "nodes.json"):
        cfg = HERE / "config" / cfg_name
        if cfg.is_file():
            yield f"config/{cfg_name}", cfg


def _tar_bytes(tar: tarfile.TarFile, name: str, data: bytes, mtime: float = 0) -> None:
    ti = tarfile.TarInfo(name)
    ti.size = len(data)
    ti.mtime = int(mtime)
    tar.addfile(ti, io.BytesIO(data))


def pack_state(seq: int = 0, state_ts: float | None = None) -> tuple[bytes, str]:
    """Create a compressed tar.gz of hot state (safe SQLite backup for boards.db) + content sha256."""
    ts = state_ts if state_ts is not None else time.time()
    buf = io.BytesIO()
    content_hasher = hashlib.sha256()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=3) as tar:
        _tar_bytes(tar, "_cluster_meta.json",
                   json.dumps({"from": NODE_NAME, "tier": tier_of(), "ts": ts, "seq": seq}).encode(), ts)
        for arc, path in _state_files():
            _add_path(tar, path, arc, content_hasher)
    return buf.getvalue(), content_hasher.hexdigest()


# --- state sync in pieces: a standby gets only what changed (ticket 0c7a5874) ---
# The whole state is ~8 MB compressed, a normal change a few KB. Sent whole in one request, it could not get through a
# slow line within SYNC_TIMEOUT, and every retry started again from zero.

def _blocks_dir() -> Path:
    """On a standby: the pieces of the last state it received."""
    return VAR / "sync_blocks"


def _block_id(data: bytes) -> str:
    return hashlib.blake2b(data, digest_size=16).hexdigest()


def snapshot_state(seq: int = 0, state_ts: float | None = None) -> tuple[dict, dict[str, bytes]]:
    """The hot state as a plan {meta, files: {name: [piece ids]}} and the pieces by id."""
    ts = state_ts if state_ts is not None else time.time()
    files: dict[str, list[str]] = {}
    blocks: dict[str, bytes] = {}
    for arc, path in _state_files():
        try:
            data = path.read_bytes()
        except OSError as e:
            log.warning("cluster pack skipped %s: %s", path, e)
            continue
        ids = files[arc] = []
        for i in range(0, len(data), STATE_BLOCK):
            piece = data[i:i + STATE_BLOCK]
            ids.append(_block_id(piece))
            blocks[ids[-1]] = piece
    return {"meta": {"from": NODE_NAME, "tier": tier_of(), "ts": ts, "seq": seq}, "files": files}, blocks


def plan_id(plan: dict) -> str:
    """Same id = same content, whatever the time and number of the snapshot."""
    return hashlib.sha256(json.dumps(plan["files"], sort_keys=True).encode()).hexdigest()


def _plan_blocks(plan: dict) -> list[str]:
    ids = list(dict.fromkeys(b for file_ids in plan["files"].values() for b in file_ids))
    if not all(re.fullmatch(r"[0-9a-f]{32}", b) for b in ids):
        raise ValueError("bad piece id in the state plan")
    return ids


def missing_blocks(plan: dict) -> list[str]:
    have = {p.name for p in _blocks_dir().iterdir()} if _blocks_dir().is_dir() else set()
    return [b for b in _plan_blocks(plan) if b not in have]


def pack_blocks(ids: list[str], blocks: dict[str, bytes]) -> list[bytes]:
    """The pieces as uploads of at most about STATE_UPLOAD_BYTES compressed."""
    out: list[bytes] = []
    cur, size = [], 0
    for b in ids:
        packed = gzip.compress(blocks[b], compresslevel=3, mtime=0)
        if cur and size + len(packed) > STATE_UPLOAD_BYTES:
            out.append(b"".join(cur))
            cur, size = [], 0
        cur.append(len(packed).to_bytes(4, "big") + packed)
        size += len(packed)
    if cur:
        out.append(b"".join(cur))
    return out


def store_blocks(blob: bytes) -> int:
    """Keep uploaded pieces on disk, so a push that breaks off continues where it stopped."""
    _blocks_dir().mkdir(parents=True, exist_ok=True)
    _blocks_dir().chmod(0o700)                  # the state holds tokens
    pos = count = 0
    while pos < len(blob):
        end = pos + 4 + int.from_bytes(blob[pos:pos + 4], "big")
        if end > len(blob):
            raise ValueError("cut-off upload of state pieces")
        data = gzip.decompress(blob[pos + 4:end])
        dst = _blocks_dir() / _block_id(data)
        tmp = _blocks_dir() / f".{dst.name}.tmp"
        tmp.write_bytes(data)
        tmp.replace(dst)
        pos, count = end, count + 1
    return count


def apply_plan(plan: dict) -> tuple[list[str], dict]:
    """Put a planned state in place once all its pieces are here. Returns (pieces still missing, meta)."""
    missing = missing_blocks(plan)
    if missing:
        return missing, {}
    blocks: dict[str, bytes] = {}
    for b in _plan_blocks(plan):
        data = (_blocks_dir() / b).read_bytes()
        if _block_id(data) != b:             # damaged on disk: ask for it again
            (_blocks_dir() / b).unlink(missing_ok=True)
            missing.append(b)
        blocks[b] = data
    if missing:
        return missing, {}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        _tar_bytes(tar, "_cluster_meta.json", json.dumps(plan["meta"]).encode())
        for arc, ids in plan["files"].items():
            _tar_bytes(tar, arc, b"".join(blocks[b] for b in ids))
    meta = unpack_state(buf.getvalue())
    for p in _blocks_dir().iterdir() if _blocks_dir().is_dir() else ():
        if p.name not in blocks:
            p.unlink(missing_ok=True)
    return [], meta


async def push_state(client: httpx.AsyncClient, base_url: str, plan: dict, blocks: dict[str, bytes]) -> bool:
    """Bring one peer to this state, sending only the pieces it lacks. False: it runs Jarvis itself and refused.
    A peer on older code, without the plan endpoint, gets the whole archive."""
    headers = {**auth_headers(), "Content-Type": "application/gzip",
               "X-Cluster-Holder": NODE_NAME, "X-Cluster-Tier": str(tier_of())}
    body = await asyncio.to_thread(lambda: gzip.compress(json.dumps(plan).encode(), compresslevel=3))
    for _ in range(3):                       # the plan, its missing pieces, the plan again (a spare for a damaged piece)
        r = await client.post(f"{base_url}/cluster/sync/plan", content=body, headers=headers, timeout=SYNC_TIMEOUT)
        if r.status_code == 409:
            return False
        res = {}
        if r.status_code not in (404, 405):
            r.raise_for_status()
            res = r.json()
        if res.get("applied"):
            return True
        if "missing" not in res:
            blob, _ = await asyncio.to_thread(pack_state, plan["meta"]["seq"], plan["meta"]["ts"])
            r = await client.post(f"{base_url}/cluster/sync", content=blob, headers=headers, timeout=SYNC_TIMEOUT)
            if r.status_code == 409:
                return False
            r.raise_for_status()
            return True
        for chunk in await asyncio.to_thread(pack_blocks, res["missing"], blocks):
            r = await client.post(f"{base_url}/cluster/sync/blocks", content=chunk, headers=headers,
                                  timeout=SYNC_TIMEOUT)
            r.raise_for_status()
    raise RuntimeError("the peer still lacks pieces after they were sent")


def _safe_extract_member(member: tarfile.TarInfo, dest_dir: Path) -> Path | None:
    if member.islnk() or member.issym() or not member.isfile():
        return None
    rel = Path(member.name)
    if rel.is_absolute() or ".." in rel.parts:
        return None
    return dest_dir / rel


def _mirror_pending_reports(src: Path) -> None:
    """The holder's saved-report folder is a list of what is still being delivered: a file there is removed once its
    report was handled. The restore only copies files in, so those removals never reached this node and every report
    ever in flight stayed here, to be sent again when this node starts as the holder (ticket 57a19179). Mirror the
    folder: what the holder no longer has is handled."""
    dst = STATE / "pending_reports"
    keep = {p.name for p in src.glob("*.json")} if src.is_dir() else set()
    for p in dst.glob("*.json") if dst.is_dir() else ():
        if p.name not in keep:
            p.unlink(missing_ok=True)


def unpack_state(blob: bytes) -> dict:
    """Extract hot state archive atomically into local VAR/STATE/config. Returns _cluster_meta dict."""
    meta: dict = {}
    with tempfile.TemporaryDirectory(prefix="jarvis-sync-") as td:
        tmp_root = Path(td)
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:*") as tar:
            for member in tar.getmembers():
                target = _safe_extract_member(member, tmp_root)
                if target is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                f = tar.extractfile(member)
                if f is not None:
                    target.write_bytes(f.read())

        meta_file = tmp_root / "_cluster_meta.json"
        if meta_file.exists():
            with contextlib.suppress(Exception):
                meta = json.loads(meta_file.read_text())

        src_state = tmp_root / "state"
        if src_state.is_dir():
            # Restore boards.db cleanly (drop stale WAL/SHM before atomic replace)
            src_db = src_state / "boards.db"
            if src_db.is_file():
                dst_db = STATE / "boards.db"
                dst_db.parent.mkdir(parents=True, exist_ok=True)
                tmp_db = STATE / ".boards.db.sync.tmp"
                tmp_db.write_bytes(src_db.read_bytes())
                (STATE / "boards.db-wal").unlink(missing_ok=True)
                (STATE / "boards.db-shm").unlink(missing_ok=True)
                tmp_db.replace(dst_db)
                with contextlib.suppress(Exception):
                    from . import localboard
                    localboard._ready.clear()

            for item in src_state.rglob("*"):
                if not item.is_file():
                    continue
                rel = item.relative_to(src_state)
                if rel == Path("boards.db") or _is_excluded_state_file(rel):
                    continue
                if rel.parts[0] in SYNC_EXCLUDE_STATE_DIRS:
                    continue
                dst = STATE / rel
                if rel == Path("agy_accounts.json"):
                    from . import accounts
                    accounts.merge_from_bytes(item.read_bytes(), target_path=dst)
                    continue
                if rel == Path("claude_token.json"):
                    from . import accounts
                    accounts.merge_claude_token_bytes(item.read_bytes())
                    continue
                if rel == Path("app_sessions.json"):
                    from . import appserver
                    appserver.merge_sessions_from_bytes(item.read_bytes(), target_path=dst)
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                tmp = dst.with_name(f".{dst.name}.sync.tmp")
                tmp.write_bytes(item.read_bytes())
                tmp.replace(dst)
            _mirror_pending_reports(src_state / "pending_reports")

        src_var = tmp_root / "var"
        if src_var.is_dir():
            for dname in FLATMATES_DIRS:
                sd = src_var / dname
                if sd.is_dir():
                    for item in sd.rglob("*"):
                        if item.is_file():
                            dst = VAR / dname / item.relative_to(sd)
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            tmp = dst.with_name(f".{dst.name}.sync.tmp")
                            tmp.write_bytes(item.read_bytes())
                            tmp.replace(dst)

        src_cfg = tmp_root / "config"
        if src_cfg.is_dir():
            for cfg_name in ("projects.json", "rules.md", "nodes.json"):
                sc = src_cfg / cfg_name
                if sc.is_file():
                    dst = HERE / "config" / cfg_name
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    tmp = dst.with_name(f".{dst.name}.sync.tmp")
                    tmp.write_bytes(sc.read_bytes())
                    tmp.replace(dst)
    from . import accounts
    accounts.apply_claude_token()   # a new token from the Mac takes effect without a restart
    return meta


def file_manifest() -> dict[str, list[int]]:
    """Return {bucket/relpath: [size, mtime_int]} for media/inbox buckets."""
    out: dict[str, list[int]] = {}
    for bucket in FILE_BUCKETS:
        bdir = STATE / bucket
        if not bdir.is_dir():
            continue
        for item in bdir.rglob("*"):
            if item.is_file() and not item.name.startswith(".") and not item.name.endswith(".tmp"):
                st = item.stat()
                key = f"{bucket}/{item.relative_to(bdir).as_posix()}"
                out[key] = [st.st_size, int(st.st_mtime)]
    return out


def diff_manifest(local: dict[str, list[int]], remote: dict[str, list[int]]) -> list[str]:
    """Files present locally that are missing or newer on remote. Expired app_files don't count: the active node
    deletes them, the standbys still have them, and every takeover copied them all back."""
    need = []
    expired = time.time() - APP_FILES_KEEP
    for rel, (sz, mt) in sorted(local.items()):
        if rel.startswith("app_files/") and mt < expired:
            continue
        r = remote.get(rel)
        if not r or r[0] != sz or mt > r[1] + 2:
            need.append(rel)
    return need


def pack_files(relpaths: list[str], max_bytes: int = 8 * 1024 * 1024) -> list[bytes]:
    """Pack selected bucket relpaths into bounded tar.gz chunks."""
    chunks: list[bytes] = []
    buf = io.BytesIO()
    tar = tarfile.open(fileobj=buf, mode="w:gz", compresslevel=1)
    cur_size = 0
    for rel in relpaths:
        parts = Path(rel).parts
        if not parts or parts[0] not in FILE_BUCKETS or ".." in parts:
            continue
        src = STATE / rel
        if not src.is_file():
            continue
        st = src.stat()
        if cur_size > 0 and cur_size + st.st_size > max_bytes:
            tar.close()
            chunks.append(buf.getvalue())
            buf = io.BytesIO()
            tar = tarfile.open(fileobj=buf, mode="w:gz", compresslevel=1)
            cur_size = 0
        _add_path(tar, src, rel)
        cur_size += st.st_size
    tar.close()
    if cur_size > 0:
        chunks.append(buf.getvalue())
    return chunks


def unpack_files(blob: bytes) -> int:
    """Extract media/inbox files safely into STATE."""
    count = 0
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        for member in tar.getmembers():
            rel = Path(member.name)
            if not member.isfile() or rel.is_absolute() or ".." in rel.parts:
                continue
            if not rel.parts or rel.parts[0] not in FILE_BUCKETS:
                continue
            f = tar.extractfile(member)
            if f is None:
                continue
            dst = STATE / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(f".{dst.name}.sync.tmp")
            tmp.write_bytes(f.read())
            tmp.replace(dst)
            if member.mtime:
                with contextlib.suppress(OSError):
                    os.utime(dst, (member.mtime, member.mtime))
            count += 1
    return count


async def sync_files_to(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    max_chunks: int = 2,
    chunk_bytes: int = 4 * 1024 * 1024,
) -> int:
    """Push missing/newer bucket files incrementally in bounded chunks. Returns files uploaded."""
    r = await client.get(f"{base_url}/cluster/files/manifest", headers=headers, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    remote_manifest = r.json().get("files", {})
    missing = diff_manifest(file_manifest(), remote_manifest)
    if not missing:
        return 0
    chunks = await asyncio.to_thread(pack_files, missing, chunk_bytes)
    sent_chunks = 0
    for chunk in chunks[:max_chunks]:
        up = await client.post(
            f"{base_url}/cluster/files/upload",
            content=chunk,
            headers={**headers, "Content-Type": "application/gzip"},
            timeout=SYNC_TIMEOUT,
        )
        up.raise_for_status()
        sent_chunks += 1
    return sent_chunks


async def pull_files_from(client: httpx.AsyncClient, base_url: str, headers: dict[str, str]) -> int:
    """Pull missing/newer bucket files from a peer node during failback."""
    r = await client.get(f"{base_url}/cluster/files/manifest", headers=headers, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    remote_manifest = r.json().get("files", {})
    needed = diff_manifest(remote_manifest, file_manifest())
    if not needed:
        return 0
    pulled = 0
    batches: list[list[str]] = []
    size = 0
    for rel in needed:
        sz = int(remote_manifest[rel][0])
        if not batches or len(batches[-1]) >= 50 or size + sz > PULL_BATCH_BYTES:
            batches.append([])
            size = 0
        batches[-1].append(rel)
        size += sz
    for batch in batches:
        resp = await client.post(f"{base_url}/cluster/files/pull", json={"files": batch},
                                 headers=headers, timeout=SYNC_TIMEOUT)
        resp.raise_for_status()
        if resp.content:
            pulled += await asyncio.to_thread(unpack_files, resp.content)
    return pulled


async def push_heartbeat_and_state(client: httpx.AsyncClient, base_url: str, blob: bytes,
                                   seq: int, state_ts: float, sync_files: bool = False) -> dict:
    headers = auth_headers()
    payload = {"holder": NODE_NAME, "tier": tier_of(), "ts": time.time(), "seq": seq, "state_ts": state_ts}
    r = await client.post(f"{base_url}/cluster/heartbeat", json=payload, headers=headers, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    res = r.json()
    if res.get("need_yield"):
        return res
    if blob:
        sr = await client.post(f"{base_url}/cluster/sync", content=blob,
                               headers={**headers, "Content-Type": "application/gzip",
                                        "X-Cluster-Holder": NODE_NAME, "X-Cluster-Tier": str(tier_of())},
                               timeout=SYNC_TIMEOUT)
        sr.raise_for_status()
    if sync_files:
        with contextlib.suppress(Exception):
            await sync_files_to(client, base_url, headers)
    return res


async def push_accounts_to_peers(client: httpx.AsyncClient | None = None) -> list[str]:
    """Push the local Antigravity account pool and active selection to reachable standby peers."""
    peers = other_peers(NODE_NAME)
    if not peers or not cluster_token():
        return []
    from . import accounts

    store = await asyncio.to_thread(accounts.export_store)
    if not (store.get("accounts") or store.get("preferred_engine") or store.get("engine_at") or store.get("fallback_at")):
        return []
    headers = auth_headers()
    own_client = client is None
    c = httpx.AsyncClient() if own_client else client
    synced: list[str] = []
    try:
        async def _push(name: str, url: str) -> None:
            try:
                r = await c.post(
                    f"{url}/cluster/account",
                    json={"store": store},
                    headers=headers,
                    timeout=REQUEST_TIMEOUT,
                )
                r.raise_for_status()
                synced.append(name)
            except Exception as e:
                log.debug("cluster account push to %s skipped/failed: %s", name, _err_text(e))

        await asyncio.gather(*(_push(name, url) for name, url in peers))
    finally:
        if own_client:
            await c.aclose()
    names = {n for n, _ in peers}
    if not IS_MAC and "mac" not in names and await _push_accounts_to_mac(store):
        synced.append("mac")
    return synced


async def _push_accounts_to_mac(store: dict) -> bool:
    """The Mac has no public address (no node agent, so it's never in node_urls()): a server reaches it over
    the Mac link instead, which its standby Jarvis polls. True once the Mac has merged the store and put the
    active account into its keychain (ticket 88307078: switches reached Andijon only)."""
    from . import maclink
    if not await maclink.available(fresh=True):
        return False
    res = await maclink.call("accounts_sync", timeout=30, store=store)
    if not res.get("ok"):
        log.info("cluster account push to mac failed: %s", str(res.get("error") or "")[:200])
        return False
    want = str(store.get("active_email") or "").strip().lower()
    got = str(res.get("os_email") or "").strip().lower()
    if want and got != want:
        log.info("cluster account push to mac: its keychain is on %s, not %s", got or "nothing", want)
        return False
    return True


async def harvest_accounts_from_peers(client: httpx.AsyncClient | None = None) -> None:
    """Fetch account pools from reachable standby peers and merge into local store."""
    peers = other_peers(NODE_NAME)
    if not peers or not cluster_token():
        return
    from . import accounts

    headers = auth_headers()
    own_client = client is None
    c = httpx.AsyncClient() if own_client else client
    try:
        async def _pull(name: str, url: str) -> dict | None:
            try:
                r = await c.get(f"{url}/cluster/account", headers=headers, timeout=REQUEST_TIMEOUT)
                r.raise_for_status()
                data = r.json()
                return data.get("store") if isinstance(data, dict) else None
            except Exception as e:
                log.debug("cluster account harvest from %s skipped/failed: %s", name, _err_text(e))
                return None

        stores = await asyncio.gather(*(_pull(name, url) for name, url in peers))
        for st in stores:
            if isinstance(st, dict) and (
                st.get("accounts") or st.get("preferred_engine") or st.get("engine_at") or st.get("fallback_at")
            ):
                await asyncio.to_thread(accounts.merge_from_cluster, st, True)
    finally:
        if own_client:
            await c.aclose()


async def push_sessions_to_peers(client: httpx.AsyncClient | None = None) -> list[str]:
    """Push local app/web login sessions (and revocations) to reachable peers."""
    peers = other_peers(NODE_NAME)
    if not peers or not cluster_token():
        return []
    from . import appserver

    store = await asyncio.to_thread(appserver.export_session_store)
    if not store:
        return []
    headers = auth_headers()
    own_client = client is None
    c = httpx.AsyncClient() if own_client else client
    synced: list[str] = []
    try:
        async def _push(name: str, url: str) -> None:
            try:
                r = await c.post(
                    f"{url}/cluster/sessions",
                    json={"store": store},
                    headers=headers,
                    timeout=REQUEST_TIMEOUT,
                )
                r.raise_for_status()
                synced.append(name)
            except Exception as e:
                log.debug("cluster session push to %s skipped/failed: %s", name, _err_text(e))

        await asyncio.gather(*(_push(name, url) for name, url in peers))
    finally:
        if own_client:
            await c.aclose()
    return synced


async def harvest_sessions_from_peers(client: httpx.AsyncClient | None = None) -> None:
    """Fetch app/web login sessions from reachable peers and merge into local store."""
    peers = other_peers(NODE_NAME)
    if not peers or not cluster_token():
        return
    from . import appserver

    headers = auth_headers()
    own_client = client is None
    c = httpx.AsyncClient() if own_client else client
    try:
        async def _pull(name: str, url: str) -> dict | None:
            try:
                r = await c.get(f"{url}/cluster/sessions", headers=headers, timeout=REQUEST_TIMEOUT)
                r.raise_for_status()
                data = r.json()
                return data.get("store") if isinstance(data, dict) else None
            except Exception as e:
                log.debug("cluster session harvest from %s skipped/failed: %s", name, _err_text(e))
                return None

        stores = await asyncio.gather(*(_pull(name, url) for name, url in peers))
        for st in stores:
            if isinstance(st, dict) and st:
                await asyncio.to_thread(appserver.merge_sessions_from_cluster, st)
    finally:
        if own_client:
            await c.aclose()


async def acquire_before_start() -> str:
    """Run before Jarvis connects to Telegram/appserver whenever this node starts Jarvis.
    Yields any running lower-priority node, then pulls the newest state from whichever peer has it
    (a lower one that was covering for us, or a higher one that went down after syncing it to the others).
    Returns the previous holder name if state was recovered from another node, else ''."""
    from . import accounts

    await asyncio.to_thread(accounts.reconcile_local, True)
    peers = other_peers(NODE_NAME)
    if not peers or not cluster_token():
        return ""
    if IS_MAC:
        while not await check_internet():
            log.warning("cluster: waiting for internet before starting Jarvis on Mac (split-brain guard)")
            await asyncio.sleep(5)

    headers = auth_headers()
    local_meta = load_local_meta()
    local_ts = max(float(local_meta.get("last_active_ts") or 0.0), float(local_meta.get("state_ts") or 0.0),
                   float(load_lease().get("state_ts") or 0.0))      # state synced to us by the last holder
    best_url, best_name, best_ts, best_seq = "", "", local_ts, 0
    any_reachable = False
    my_tier = tier_of()

    async with httpx.AsyncClient() as client:
        for attempt in range(3):
            statuses: dict[str, dict] = {}
            for name, url in peers:
                try:
                    resp = await client.get(f"{url}/cluster/status", headers=headers, timeout=REQUEST_TIMEOUT)
                    resp.raise_for_status()
                    statuses[name] = resp.json()
                    any_reachable = True
                except Exception as e:
                    log.debug("cluster status %s failed: %s", name, e)
            if any_reachable or attempt == 2:
                break
            await asyncio.sleep(2)

        if not any_reachable:
            log.warning("cluster: failover servers unreachable while internet is up; starting %s locally", NODE_NAME)
            save_local_meta({**local_meta, "last_active_ts": time.time()})
            return ""

        for name, url in peers:
            st = statuses.get(name)
            if not st:
                continue
            if (st.get("primary") or primary_node()) != primary_node():
                log.error("cluster: %s says the primary is %s but this node says %s: set the same "
                          "JARVIS_PRIMARY in every node's .env", name, st.get("primary"), primary_node())
            if tier_of(name) > my_tier and (st.get("jarvis_running") or st.get("active_holder") == name):
                try:
                    yr = await client.post(f"{url}/cluster/yield",
                                           json={"requester": NODE_NAME, "tier": my_tier},
                                           headers=headers, timeout=30.0)
                    yr.raise_for_status()
                    ydata = yr.json()
                    log.info("cluster: yielded %s (was_active=%s, state_ts=%.1f)", name, ydata.get("was_active"), ydata.get("state_ts", 0))
                    st = {**st, **ydata}
                except Exception as e:
                    log.warning("cluster: yield on %s failed: %s", name, e)
            sts = float(st.get("server_authored_ts") or 0.0)
            sseq = int(st.get("state_seq") or 0)
            if sts > best_ts and (st.get("was_active") or sts > local_ts):
                best_ts, best_seq, best_url, best_name = sts, sseq, url, name

        if best_url:
            try:
                sr = await client.get(f"{best_url}/cluster/state", headers=headers, timeout=SYNC_TIMEOUT)
                sr.raise_for_status()
                meta = await asyncio.to_thread(unpack_state, sr.content)
                await pull_files_from(client, best_url, headers)
                log.info("cluster: recovered state from %s (seq=%s)", best_name, meta.get("seq"))
            except Exception:
                log.exception("cluster: failed to pull state from %s", best_name)
                best_name = ""

        # Sync Antigravity account pool across peers (harvest any offline switches/accounts, then broadcast active)
        with contextlib.suppress(Exception):
            await harvest_accounts_from_peers(client)
            await push_accounts_to_peers(client)

        # Sync app/web login sessions across peers so failovers never drop valid sessions
        with contextlib.suppress(Exception):
            await harvest_sessions_from_peers(client)
            await push_sessions_to_peers(client)

        # Send fast lightweight initial heartbeat so standby nodes lock our active lease immediately;
        # hot state (~2 MB) and media buckets sync asynchronously via background loops.
        now = time.time()
        seq = max(int(local_meta.get("seq") or 0), best_seq) + 1

        async def _init_hb(url: str):
            with contextlib.suppress(Exception):
                await push_heartbeat_and_state(client, url, b"", seq, now, sync_files=False)

        await asyncio.gather(*(_init_hb(url) for _, url in peers))
        save_local_meta({"last_active_ts": now, "seq": seq, "last_sync_sha": local_meta.get("last_sync_sha", "") if not best_url else ""})

    return best_name


STANDBY_NAME = "cluster_standby"     # var/state/<this>: the Mac's Jarvis is waiting as a standby (watchdog.sh skips it)
STANDBY_POLL = 20
STANDBY_PULL_EVERY = 300


def standby_expected() -> bool:
    """Will this node's Jarvis wait as a standby (the Mac while a server is the primary)?"""
    return IS_MAC and not is_primary() and bool(cluster_token()) and bool(higher_peers(NODE_NAME))


async def wait_while_standby(poll: float = STANDBY_POLL, clock: Callable[[], float] = time.time) -> str:
    """The Mac has no node agent: when it isn't the primary, its Jarvis (started by launchd) waits here
    until it is needed. It is needed when every higher-priority server is either unreachable, or reachable
    but not running Jarvis for longer than the time it gets to start it (LEASE_TTL plus the stagger),
    and the Mac itself is online. Meanwhile it pulls the active node's state every few minutes, so it
    takes over with fresh boards and memory. Returns why it stopped waiting ('' = it's the primary)."""
    if not IS_MAC or is_primary() or not cluster_token():
        return ""
    higher = higher_peers(NODE_NAME)
    if not higher:
        return ""
    headers = auth_headers()
    limit = LEASE_TTL + 45 * (tier_of() - 1)     # what a server of our tier would wait before promoting
    down_since: float | None = None
    last_pull = 0.0
    standby_file = STATE / STANDBY_NAME
    log.info("cluster: %s is the primary; the Mac's Jarvis waits as a standby", primary_node())
    try:
        async with httpx.AsyncClient() as client:
            while True:
                _write_json(standby_file, {"pid": os.getpid(), "at": clock(), "primary": primary_node()})
                now = clock()
                holder_url, holder_ts = "", 0.0
                anyone_up = False
                for name, url in higher:
                    try:
                        r = await client.get(f"{url}/cluster/status", headers=headers, timeout=REQUEST_TIMEOUT)
                        r.raise_for_status()
                        st = r.json()
                    except Exception as e:
                        log.debug("standby: status of %s failed: %s", name, _err_text(e))
                        continue
                    if st.get("jarvis_running"):
                        anyone_up = True
                        ts = float(st.get("server_authored_ts") or 0.0)
                        if ts >= holder_ts:
                            holder_url, holder_ts = url, ts
                if anyone_up:
                    down_since = None
                    if holder_url and now - last_pull >= STANDBY_PULL_EVERY:
                        last_pull = now
                        with contextlib.suppress(Exception):
                            sr = await client.get(f"{holder_url}/cluster/state", headers=headers, timeout=SYNC_TIMEOUT)
                            sr.raise_for_status()
                            meta = await asyncio.to_thread(unpack_state, sr.content)
                            from . import accounts      # the pulled account pool only merged the file: put its
                            with contextlib.suppress(Exception):   # active account into the keychain too
                                await asyncio.to_thread(accounts.apply_if_needed)
                            await pull_files_from(client, holder_url, headers)
                            save_local_meta({**load_local_meta(), "state_ts": float(meta.get("ts") or holder_ts)})
                elif not await check_internet():
                    down_since = None      # we are the one that's cut off: that says nothing about the servers
                else:
                    down_since = down_since if down_since is not None else now
                    if now - down_since >= limit:
                        why = f"no higher-priority node has run Jarvis for {now - down_since:.0f}s"
                        log.warning("cluster: Mac takes over (%s)", why)
                        return why
                await asyncio.sleep(poll)
    finally:
        standby_file.unlink(missing_ok=True)


def _err_text(e: Exception) -> str:
    msg = str(e).strip()
    return f"{type(e).__name__}: {msg}" if msg else type(e).__name__


async def _state_sync_loop(peers: list[tuple[str, str]], state_ref: dict) -> None:
    """Push what changed in the hot var/ state to each peer, without blocking heartbeats. Every peer has its own push:
    one on a slow line must not hold back the others (ticket 0c7a5874)."""
    peer_sha: dict[str, str] = {}
    pushes: dict[str, asyncio.Task] = {}
    last_pack = 0.0

    async def _push_one(client: httpx.AsyncClient, name: str, url: str, plan: dict, blocks: dict, sha: str) -> None:
        try:
            if await push_state(client, url, plan, blocks):
                peer_sha[name] = sha
                log.debug("cluster: synced state (seq=%d) to %s", plan["meta"]["seq"], name)
        except Exception as e:
            log.warning("cluster state sync to %s failed: %s", name, _err_text(e))

    async with httpx.AsyncClient() as client:
        try:
            while True:
                await asyncio.sleep(5)
                now = time.time()
                idle = [(n, u) for n, u in peers if n not in pushes or pushes[n].done()]
                if now - last_pack < HEARTBEAT_EVERY or not idle:
                    continue
                last_pack = now
                seq = int(state_ref.get("seq") or 0) + 1
                plan, blocks = await asyncio.to_thread(snapshot_state, seq, now)
                sha = plan_id(plan)
                for name, url in idle:
                    if peer_sha.get(name) != sha:
                        pushes[name] = asyncio.create_task(_push_one(client, name, url, plan, blocks, sha))
        finally:
            for t in pushes.values():
                t.cancel()
            await asyncio.gather(*pushes.values(), return_exceptions=True)


async def _file_sync_loop(peers: list[tuple[str, str]]) -> None:
    """Trickle media/inbox/memory buckets to standby peers in bounded chunks without blocking heartbeats."""
    headers = auth_headers()
    await asyncio.sleep(20)
    async with httpx.AsyncClient() as client:
        while True:
            for name, url in peers:
                try:
                    sent = await sync_files_to(client, url, headers, max_chunks=2, chunk_bytes=2 * 1024 * 1024)
                    if sent:
                        log.info("cluster: uploaded %d incremental file chunk(s) to %s", sent, name)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.debug("cluster file sync to %s skipped/failed: %s", name, _err_text(e))
            await asyncio.sleep(90)


async def hand_back(client: httpx.AsyncClient, name: str, url: str, seq: int) -> bool:
    """Give a returning higher-priority node our final state and media, then release the lease so it
    starts Jarvis at once (instead of waiting for our heartbeats to expire)."""
    headers = auth_headers()
    ok = True
    try:
        plan, blocks = await asyncio.to_thread(snapshot_state, seq + 1, time.time())
        if not await push_state(client, url, plan, blocks):
            raise RuntimeError("it already runs Jarvis")
        for _ in range(10):                      # media can be big: bounded, the rest trickles later
            if not await sync_files_to(client, url, headers, max_chunks=4):
                break
    except Exception as e:
        ok = False
        log.warning("cluster: final state hand-back to %s failed: %s", name, _err_text(e))
    with contextlib.suppress(Exception):
        await client.post(f"{url}/cluster/heartbeat",
                          json={"holder": NODE_NAME, "tier": tier_of(), "ts": time.time(), "released": True},
                          headers=headers, timeout=REQUEST_TIMEOUT)
    # Give the receiving higher-priority node time to start Jarvis before our supervisor tries to re-promote
    if not is_primary():
        lease = load_lease()
        lease["yield_until"] = max(float(lease.get("yield_until") or 0.0), time.time() + YIELD_HOLD)
        if lease.get("active_holder") == NODE_NAME:
            lease["active_holder"] = name
        save_lease(lease)
    log.info("cluster: handed Jarvis back to %s (state %s)", name, "sent" if ok else "NOT sent")
    return ok


async def heartbeat_loop(on_lease_lost: Callable[[str], Awaitable[None]]) -> None:
    """Keep every other server updated with lightweight heartbeats and detect Mac sleep / yield.
    A higher-priority node that comes back answers our heartbeat with need_yield + reclaim: we then
    hand it our latest state and release the lease before stopping, so it starts with nothing lost.
    A lower-priority node that also runs Jarvis only gets us to stop if we were cut off ourselves (nobody confirmed
    our heartbeats for LEASE_TTL, so it covered for us and has the newer state). Otherwise it was the one cut off:
    we keep running, and our answer to its own heartbeat stops it."""
    peers = other_peers(NODE_NAME)
    if not peers or not cluster_token():
        return
    last_confirmed_hb = time.time()
    last_hb_sent = 0.0
    cut_off_until = 0.0            # until then a lower node may have covered for us while we were cut off
    local_meta = load_local_meta()
    state_ref = {"seq": int(local_meta.get("seq") or 0)}
    state_sync_task = asyncio.create_task(_state_sync_loop(peers, state_ref), name="cluster-state-sync")
    file_sync_task = asyncio.create_task(_file_sync_loop(peers), name="cluster-file-sync")

    try:
        async with httpx.AsyncClient() as client:
            while True:
                # Measure ONLY sleep duration so slow network calls never trigger false sleep detection
                sleep_t0 = time.time()
                await asyncio.sleep(SLEEP_CHECK_EVERY)
                now = time.time()
                sleep_elapsed = now - sleep_t0

                if sleep_elapsed > SLEEP_CHECK_EVERY + 25:
                    log.warning("cluster: detected system sleep/pause jump of %.0fs", sleep_elapsed)
                    if now - last_confirmed_hb > LEASE_TTL - 20:
                        await on_lease_lost(f"woke after {sleep_elapsed:.0f}s pause; re-acquiring cluster lease safely")
                        return

                if now - last_hb_sent < HEARTBEAT_EVERY:
                    continue

                if now - last_confirmed_hb > LEASE_TTL:
                    cut_off_until = now + LEASE_TTL

                state_ref["seq"] += 1
                seq = state_ref["seq"]

                async def _send_one(name: str, url: str):
                    try:
                        return name, await push_heartbeat_and_state(client, url, b"", seq, now, sync_files=False), None
                    except Exception as e:
                        return name, None, e

                results = await asyncio.gather(*(_send_one(name, url) for name, url in peers))
                any_ok = False
                for name, res, err in results:
                    if err is not None:
                        # a higher-priority node is down (that's why we hold Jarvis): not worth a warning each time
                        (log.debug if tier_of(name) < tier_of() else log.warning)(
                            "cluster heartbeat to %s failed: %s", name, _err_text(err))
                        continue
                    if res and res.get("need_yield"):
                        holder = res.get("active_holder") or name
                        if res.get("reclaim"):
                            if tier_of(name) >= tier_of():
                                log.warning("cluster: ignoring reclaim from %s (tier %d >= our tier %d)",
                                            name, tier_of(name), tier_of())
                                continue
                            state_sync_task.cancel()      # no later push may re-claim the lease we release
                            file_sync_task.cancel()
                            url = dict(peers)[name]
                            await hand_back(client, name, url, seq)
                            await on_lease_lost(f"{holder} (higher priority) is back; handed it our state")
                            return
                        if tier_of(name) > tier_of() and now >= cut_off_until:
                            log.warning("cluster: %s started Jarvis while we hold it; keeping it (we have priority, it will stop)", name)
                            continue
                        await on_lease_lost(f"failover node {holder} is currently active; yielding for clean handback")
                        return
                    any_ok = True
                last_hb_sent = time.time()
                if any_ok:
                    last_confirmed_hb = last_hb_sent
                    local_meta = {**local_meta, "last_active_ts": last_hb_sent, "seq": seq}
                    save_local_meta(local_meta)
                from . import accounts
                with contextlib.suppress(Exception):
                    if await asyncio.to_thread(accounts.reconcile_local, True):
                        await push_accounts_to_peers(client)
    finally:
        state_sync_task.cancel()
        file_sync_task.cancel()


async def _ssh_ask_fallback(host: str, question: str) -> dict | None:
    """Fall back to SSH RPC when `node-<host>.sanjarbek17.uz` is unreachable from Mac."""
    if not IS_MAC:
        return None
    ssh_host = node_ssh_host(host)
    cmd_remote = "cd ~/dev/side_project/projects/jarvis && .venv/bin/python scripts/node_agent.py --rpc POST /ask"
    proc = await asyncio.create_subprocess_exec(
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", ssh_host, cmd_remote,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(json.dumps({"question": question}).encode()), timeout=95.0)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        return None
    if proc.returncode != 0:
        return None
    with contextlib.suppress(Exception):
        return json.loads(out.decode(errors="replace").splitlines()[-1])
    return None


async def ask_server(server: str, question: str) -> str:
    """Query an always-on Node Agent over HTTPS, falling back to SSH."""
    key = server.strip().lower()
    urls = node_urls()
    match = next((n for n in urls if n == key or key in n), None)
    if not match:
        return f"Unknown server {server!r}. Available servers: {', '.join(sorted(urls))}."
    tok = cluster_token()
    if not tok:
        return "JARVIS_CLUSTER_TOKEN is not configured in .env."
    q = question.strip()
    if not q:
        return "Please provide a question for the server agent."
    https_err = ""
    try:
        async with httpx.AsyncClient() as client:
            r = await client.post(
                f"{urls[match]}/ask",
                json={"question": q},
                headers={"Authorization": f"Bearer {tok}"},
                timeout=90.0,
            )
        if r.status_code == 401:
            return f"Authentication failed when talking to {match} node agent."
        r.raise_for_status()
        data = r.json()
        if not data.get("ok"):
            return f"{match} agent error: {data.get('error', 'unknown error')}"
        return data.get("answer") or "(empty answer)"
    except Exception as e:
        https_err = _err_text(e)
        log.warning("HTTPS ask_server %s failed (%s); trying SSH fallback", match, https_err)

    ssh_data = await _ssh_ask_fallback(match, q)
    if ssh_data:
        if not ssh_data.get("ok"):
            return f"{match} agent error (via SSH): {ssh_data.get('error', 'unknown error')}"
        return ssh_data.get("answer") or "(empty answer)"
    return f"Couldn't reach {match} node agent ({urls[match]}: {https_err}, SSH fallback also failed)."
