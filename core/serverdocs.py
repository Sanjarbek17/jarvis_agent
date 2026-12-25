"""Sanjar's server docs on every node, so server tickets don't need the Mac (ticket 691e63e1).

The docs (the "BH Group/Servers" folder the servers-docs skill describes) live in Google Drive, and only the Mac has
Drive. A ticket that ran on Namangan had to read and write them through the Mac and got stuck when the Mac went
offline. Now every server keeps its own copy at ~/dev/servers-docs (MIRROR) that workers read and edit directly, and
the Mac's Jarvis syncs it with Drive both ways every few minutes, whether it's the primary or the standby:

- three-way, per file: the hashes both sides had at the last sync (the base, kept per server on the Mac) tell which
  side changed. One side changed -> copied to the other (a delete too). Both changed -> the newer file stays and the
  other is kept beside it as "<name>.conflict-<side>-<time>.<ext>" on both sides, and Sanjar is told.
- an edit beats a delete; a side that looks wiped (Drive not mounted, empty folder) or a round that would delete many
  files is skipped, not mirrored.
- edits made on a server while the Mac is away go up to Drive when it's back.
- no git and no GitHub: the docs hold server passwords (his rule: secrets never go into git). Files go over the same
  SSH the Mac already uses for the servers' .env files (core/gitsync.py).

The Mac's ~/.claude/skills go to the servers too (Mac -> servers only), with the Drive path in them pointed at the
mirror, so workers there have servers-docs, taxi-server and the rest.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

from . import treesync
from .config import IS_MAC, REMOTE_HOSTS, STATE, node_ssh_host, remote_hosts

log = logging.getLogger("jarvis.serverdocs")

MIRROR_REL = "dev/servers-docs"                 # under the servers' home folder
MIRROR = "~/" + MIRROR_REL
SKILLS = "~/.claude/skills"
INTERVAL = 180
SSH_TIMEOUT = 120
SAVED = STATE / "mac" / "servers_docs.json"     # STATE/mac never leaves the Mac (core/cluster.py)
MAX_DELETES = 10                                # more deletions than this in one round (and over 20% of the files)
DRIVE_GLOBS = ("GoogleDrive-*/.shortcut-targets-by-id/*/BH Group/Servers", "GoogleDrive-*/My Drive/BH Group/Servers")
DRIVE_PATH_RE = re.compile(
    r"(?:/Users/[^/\s\"'`]+|~|\$HOME|\$\{HOME\})/Library/CloudStorage/GoogleDrive-[^/\s\"'`]+/"
    r"(?:\.shortcut-targets-by-id/[^/\s\"'`]+/|My\\? Drive/)BH\\? Group/Servers")

PROMPT_NOTE = f"""- Sanjar's server docs (the Google Drive "BH Group/Servers" folder the servers-docs skill describes: one folder
  per server, connection notes, every service) are synced to server nodes too, at {MIRROR}; on the Mac they're the
  Drive folder itself. Read and edit them there directly, no Mac needed: the Mac's Jarvis syncs them with Drive both
  ways every few minutes (edits made while the Mac is offline go up when it's back). They hold passwords: never
  copy them into git, tickets or messages."""


def drive_root() -> Path | None:
    """The Servers folder in the Mac's Google Drive (SERVERS_DOCS_DRIVE in .env overrides the search)."""
    if env := os.environ.get("SERVERS_DOCS_DRIVE", "").strip():
        p = Path(env).expanduser()
        return p if p.is_dir() else None
    base = Path.home() / "Library" / "CloudStorage"
    for pattern in DRIVE_GLOBS:
        for p in sorted(base.glob(pattern)):
            if p.is_dir():
                return p
    return None


def plan(base: dict, mine: dict, theirs: dict) -> dict:
    """What to do for each file from the hashes at the last sync (base) and now on the source (mine: the Drive
    side) and the mirror (theirs). Returns lists: push (mine -> theirs), pull (theirs -> mine), delete_theirs,
    delete_mine, conflicts."""
    out = {"push": [], "pull": [], "delete_theirs": [], "delete_mine": [], "conflicts": []}
    for rel in sorted(set(base) | set(mine) | set(theirs)):
        b, m, t = base.get(rel), mine.get(rel), theirs.get(rel)
        if m == t:
            continue
        if t == b:                                   # only mine changed
            out["delete_theirs" if m is None else "push"].append(rel)
        elif m == b:                                 # only theirs changed
            out["delete_mine" if t is None else "pull"].append(rel)
        elif m is None:                              # deleted here, edited there: the edit wins
            out["pull"].append(rel)
        elif t is None:
            out["push"].append(rel)
        else:
            out["conflicts"].append(rel)
    return out


def conflict_name(rel: str, side: str, when: float) -> str:
    p = Path(rel)
    return str(p.with_name(f"{p.stem}.conflict-{side}-{time.strftime('%Y%m%d-%H%M', time.localtime(when))}{p.suffix}"))


def too_many_deletes(n: int, total: int) -> bool:
    return n > MAX_DELETES and n > total * 0.2


class Remote:
    """treesync on a server over SSH (`ssh <host> python3 -c <treesync source> ...`)."""

    def __init__(self, host: str, argv_prefix: list[str] | None = None):
        self.host = host
        self.prefix = argv_prefix          # tests run it locally instead of over SSH

    def _run(self, cmd: str, root: str, data: bytes = b"") -> bytes:
        code = Path(treesync.__file__).read_text()
        if self.prefix is not None:
            argv = [*self.prefix, code, cmd, root]
        else:
            remote = " ".join(shlex.quote(a) for a in ("python3", "-c", code, cmd, root))
            argv = ["ssh", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes", node_ssh_host(self.host), remote]
        r = subprocess.run(argv, input=data, capture_output=True, timeout=SSH_TIMEOUT)
        if r.returncode:
            raise RuntimeError(f"{self.host} {cmd}: {r.stderr.decode(errors='replace').strip()[-300:]}")
        return r.stdout

    def manifest(self, root: str) -> dict:
        return json.loads(self._run("manifest", root))

    def get(self, root: str, rels: list[str]) -> dict[str, tuple[bytes, int]]:
        import io
        import tarfile
        blob = self._run("get", root, json.dumps(rels).encode())
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
            return {m.name: (tar.extractfile(m).read(), int(m.mtime)) for m in tar.getmembers() if m.isfile()}

    def apply(self, root: str, blob: bytes) -> dict:
        return json.loads(self._run("apply", root, blob))


def _load() -> dict:
    try:
        return json.loads(SAVED.read_text())
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    SAVED.parent.mkdir(parents=True, exist_ok=True)
    tmp = SAVED.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, SAVED)


def _unreadable_set(manifest: dict, candidates: set[str]) -> set[str]:
    bad = set(manifest.get("unreadable", ())) & candidates
    dirs = set(manifest.get("unreadable_dirs", ()))
    if not dirs:
        return bad
    if "" in dirs:
        return set(candidates)
    prefixes = tuple(d + "/" for d in dirs)
    return bad | {r for r in candidates if r in dirs or r.startswith(prefixes)}


def sync_host(remote: Remote, root: Path, base: dict, cache: dict, now: float | None = None) -> tuple[dict, dict]:
    """One round of Drive <-> one server's mirror. Returns (the new base, a report)."""
    now = now or time.time()
    mine_m = treesync.manifest(str(root), cache)
    theirs_m = remote.manifest(MIRROR)
    if not theirs_m["exists"]:
        base = {}                                # a new or wiped server: copy everything there, delete nothing
    mine = {r: v[0] for r, v in mine_m["files"].items()}
    theirs = {r: v[0] for r, v in theirs_m["files"].items()}
    candidates = set(base) | set(mine) | set(theirs)
    unreadable_mine = _unreadable_set(mine_m, candidates)
    unreadable_theirs = _unreadable_set(theirs_m, candidates)
    skip_rels = unreadable_mine | unreadable_theirs
    if base and not mine_m["files"] and not skip_rels:
        return base, {"skipped": "the Drive folder looks empty (not synced yet?)"}
    p = plan(
        {r: h for r, h in base.items() if r not in skip_rels},
        {r: h for r, h in mine.items() if r not in skip_rels},
        {r: h for r, h in theirs.items() if r not in skip_rels},
    )
    mine_total = len(set(mine) | (unreadable_mine & set(base)))
    theirs_total = len(set(theirs) | (unreadable_theirs & set(base)))
    if too_many_deletes(len(p["delete_mine"]), mine_total) or too_many_deletes(len(p["delete_theirs"]), theirs_total):
        return base, {"skipped": f"would delete {len(p['delete_mine'])} Drive / {len(p['delete_theirs'])} "
                                 f"{remote.host} files at once", "plan": p}
    unreadable_count = len(skip_rels | set(mine_m.get("unreadable", ())) | set(theirs_m.get("unreadable", ())))
    if not unreadable_count and (mine_m.get("unreadable_dirs") or theirs_m.get("unreadable_dirs")):
        unreadable_count = len(mine_m.get("unreadable_dirs", ())) + len(theirs_m.get("unreadable_dirs", ()))
    if not any(p.values()):
        new_base = {r: h for r, h in mine.items() if theirs.get(r) == h}
        for r in skip_rels:
            if r in base:
                new_base[r] = base[r]
        return new_base, ({"unreadable": unreadable_count} if unreadable_count else {})

    extra: dict[str, tuple[bytes, float]] = {}   # files for the server that aren't in Drive as they are
    wanted = p["pull"] + p["conflicts"]
    fetched = remote.get(MIRROR, wanted) if wanted else {}
    for rel in p["pull"]:
        if rel in fetched:
            data, mtime = fetched[rel]
            treesync.write_file(str(root), rel, data, mtime)
    for rel in p["delete_mine"]:
        treesync.delete_file(str(root), rel)
    conflicts = []
    for rel in p["conflicts"]:
        if rel not in fetched:
            continue
        their_data, their_mtime = fetched[rel]
        mine_mtime = mine_m["files"][rel][2]
        if their_mtime > mine_mtime:             # the server's edit is newer: it stays, Drive's is kept beside it
            mine_data = (root / rel).read_bytes()
            keep = conflict_name(rel, "drive", now)
            treesync.write_file(str(root), keep, mine_data, mine_mtime)
            treesync.write_file(str(root), rel, their_data, their_mtime)
            extra[keep] = (mine_data, mine_mtime)
        else:
            keep = conflict_name(rel, remote.host, now)
            treesync.write_file(str(root), keep, their_data, their_mtime)
            extra[keep] = (their_data, their_mtime)
            p["push"].append(rel)
        conflicts.append((rel, keep))
    if p["push"] or p["delete_theirs"] or extra:
        remote.apply(MIRROR, treesync.pack(str(root), p["push"], extra, p["delete_theirs"]))

    mine = {r: v[0] for r, v in treesync.manifest(str(root), cache)["files"].items()}
    theirs = {r: v[0] for r, v in remote.manifest(MIRROR)["files"].items()}
    new_base = {r: h for r, h in mine.items() if theirs.get(r) == h}
    for r, h in base.items():                    # changed again meanwhile (or unreadable this round): keep old base
        if r not in new_base and (r in mine or r in theirs or r in skip_rels):
            new_base[r] = h
    report = {k: v for k, v in p.items() if v}
    if conflicts:
        report["conflicts"] = conflicts
    if unreadable_count:
        report["unreadable"] = unreadable_count
    return new_base, report


def skill_files(skills: Path, mirror: str = MIRROR) -> dict[str, tuple[bytes, float]]:
    """The Mac's skills as the servers get them: the Drive path in text files pointed at the mirror."""
    drive = drive_root()
    out = {}
    if not skills.is_dir():
        return out
    for rel in treesync.manifest(str(skills), follow=True)["files"]:
        full = skills / rel
        data = full.read_bytes()
        try:
            text = data.decode()
        except UnicodeDecodeError:
            pass
        else:
            if drive:
                text = text.replace(str(drive), mirror)
            data = DRIVE_PATH_RE.sub(mirror, text).encode()
        out[rel] = (data, full.stat().st_mtime)
    return out


def sync_skills(remote: Remote, skills: Path) -> int:
    """Mac -> server, new and changed files only (nothing is deleted there). Returns how many were sent."""
    files = skill_files(skills)
    theirs = {r: v[0] for r, v in remote.manifest(SKILLS)["files"].items()}
    send = {r: v for r, v in files.items() if hashlib.sha256(v[0]).hexdigest() != theirs.get(r)}
    if send:
        remote.apply(SKILLS, treesync.pack(str(skills), [], send))
    return len(send)


def sync_once(hosts=None, make_remote=Remote) -> dict:
    from . import config
    if hosts is None:
        hosts = REMOTE_HOSTS if REMOTE_HOSTS != config.REMOTE_HOSTS else remote_hosts()
    root = drive_root()
    if root is None:
        return {"skipped": "no Google Drive Servers folder on this Mac"}
    saved = _load()
    cache, bases, results = saved.setdefault("cache", {}), saved.setdefault("base", {}), {}
    for host in hosts:
        remote = make_remote(host)
        try:
            bases[host], report = sync_host(remote, root, bases.get(host, {}), cache)
            n = sync_skills(remote, Path.home() / ".claude" / "skills")
            if n:
                report["skills"] = n
        except Exception as e:                   # that server is offline or SSH failed: the next round retries
            report = {"error": str(e)[:300]}
        results[host] = report
        _save(saved)
    return results


def _tell(text: str) -> None:
    from . import outbox
    try:
        outbox.send(text=text, wait=60)
    except Exception as e:
        log.warning("server docs: couldn't tell Sanjar: %s", e)


def _process_results(results: dict, errors: dict[str, str], told: set[str],
                     unreadable: dict[str, int], tell=_tell) -> None:
    for host, r in results.items():
        if not isinstance(r, dict):
            continue
        if r.get("error"):
            if errors.get(host) != r["error"]:
                log.warning("server docs: %s: %s", host, r["error"])
            errors[host] = r["error"]
            continue
        errors.pop(host, None)
        n_unreadable = r.get("unreadable", 0)
        if n_unreadable != unreadable.get(host, 0):
            if n_unreadable:
                log.warning("server docs: %s: %d unreadable file(s) skipped", host, n_unreadable)
            unreadable[host] = n_unreadable
        logged = {k: v for k, v in r.items() if k != "unreadable"}
        if logged:
            log.info("server docs: %s: %s", host, json.dumps(logged)[:600])
        if r.get("conflicts"):
            pairs = "; ".join(f"{a} (other version kept as {Path(b).name})" for a, b in r["conflicts"])
            tell(f"📄 Server docs were edited both in Drive and on "
                 f"{host.capitalize()} at once: {pairs}. The newer one stays.")
        if r.get("skipped") and r.get("plan"):
            if host not in told:
                told.add(host)
                tell(f"⚠️ Server docs sync with {host.capitalize()} paused: it "
                     f"{r['skipped']}. Check the Servers folder in Drive.")
        else:
            told.discard(host)


async def run_forever(interval: float = INTERVAL) -> None:
    """On the Mac, for as long as its Jarvis runs (standby or primary)."""
    if not IS_MAC:
        return
    errors: dict[str, str] = {}
    told: set[str] = set()                       # a paused sync is said once, not every round
    unreadable: dict[str, int] = {}
    while True:
        try:
            results = await asyncio.to_thread(sync_once)
            await asyncio.to_thread(_process_results, results, errors, told, unreadable)
        except Exception:
            log.exception("server docs sync failed")
        await asyncio.sleep(interval)
