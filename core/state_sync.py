"""The hot var/ state as an archive or as pieces, and its transfer to a standby node (tickets 0c7a5874, 010b7eb9).

core/cluster.py decides who holds Jarvis and when to sync. This module only packs, sends and restores, and never
imports it: the caller passes in its node name, tier and auth headers.
"""
import asyncio
import contextlib
import gzip
import hashlib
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
from typing import Iterator

import httpx

from .config import HERE, STATE
from .paths import VAR

log = logging.getLogger("jarvis.cluster")

SYNC_TIMEOUT = 120.0
STATE_BLOCK = 16 * 1024               # the state is compared with a peer's copy in pieces of this size
STATE_UPLOAD_BYTES = 256 * 1024       # one upload of missing pieces: gets through a slow line well within SYNC_TIMEOUT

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


def pack_state(node: str, tier: int, seq: int = 0, state_ts: float | None = None) -> tuple[bytes, str]:
    """Create a compressed tar.gz of hot state (safe SQLite backup for boards.db) + content sha256."""
    ts = state_ts if state_ts is not None else time.time()
    buf = io.BytesIO()
    content_hasher = hashlib.sha256()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=3) as tar:
        _tar_bytes(tar, "_cluster_meta.json",
                   json.dumps({"from": node, "tier": tier, "ts": ts, "seq": seq}).encode(), ts)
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


def snapshot_state(node: str, tier: int, seq: int = 0,
                   state_ts: float | None = None) -> tuple[dict, dict[str, bytes]]:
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
    return {"meta": {"from": node, "tier": tier, "ts": ts, "seq": seq}, "files": files}, blocks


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


async def push_state(client: httpx.AsyncClient, base_url: str, plan: dict, blocks: dict[str, bytes],
                     headers: dict[str, str]) -> bool:
    """Bring one peer to this state, sending only the pieces it lacks. False: it runs Jarvis itself and refused.
    A peer on older code, without the plan endpoint, gets the whole archive. `headers`: the cluster's auth headers."""
    meta = plan["meta"]
    headers = {**headers, "Content-Type": "application/gzip",
               "X-Cluster-Holder": meta["from"], "X-Cluster-Tier": str(meta["tier"])}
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
            blob, _ = await asyncio.to_thread(pack_state, meta["from"], meta["tier"], meta["seq"], meta["ts"])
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
