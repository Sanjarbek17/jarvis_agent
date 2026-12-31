"""The Claude CLI on this machine: keep it on the current release, and check which model a run really used.

Ticket 00b07e81: remote workers ran on the CLI's default (Sonnet) because the node agent never passed --model,
and the CLI differed between nodes (2.1.336 .. 2.1.358).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import subprocess
import threading
import time
from pathlib import Path

from . import accounts

log = logging.getLogger("jarvis.claudecli")

UPDATE_EVERY = 6 * 3600        # how often a node asks the CLI for a newer release
UPDATE_TIMEOUT = 3600           # `claude update` itself gives up a download after about 10 minutes
SLOW_DOWNLOAD_LIMIT = 4 * 3600 # our own resumable download: 300 MB took 70 minutes on milliy (50-200 KB/s)
# curl exit codes another try can fix: DNS, connect, cut or stalled transfer, TLS handshake, HTTP/2 stream errors
CURL_RETRY = {5, 6, 7, 16, 18, 28, 35, 52, 55, 56, 92}
RELEASES = "https://storage.googleapis.com/claude-code-dist-86c565f3-f756-42ad-8dfa-d59b1c096819/claude-code-releases"
VERSIONS = Path.home() / ".local/share/claude/versions"   # where the native installer keeps its binaries
LINK = Path.home() / ".local/bin/claude"
PARTS = Path.home() / ".cache/claude/jarvis"
STAMP = Path.home() / ".claude" / "jarvis_update_stamp"   # per machine: var/state is synced between nodes
_lock = threading.Lock()

# what no worker may run, local or on a node
DISALLOWED_TOOLS = ["Bash(sudo:*)", "Bash(git push --force:*)", "Bash(git push -f:*)",
                    "Bash(rm -rf /:*)", "Bash(rm -rf ~:*)"]


def version() -> str:
    """The installed CLI version ('2.1.358'), '' if there is no CLI or it does not answer."""
    binary = accounts.claude_cli()
    if not binary:
        return ""
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"\d+\.\d+\.\d+", out)
    return m.group(0) if m else ""


def update(force: bool = False) -> dict:
    """Run `claude update` (installs the newest release; running workers keep the old binary until they end).
    At most once per UPDATE_EVERY unless forced. Returns {"before", "after", "ran", "output"}."""
    if not _lock.acquire(blocking=False):      # one update at a time per machine; callers must not stack downloads
        v = version()
        return {"before": v, "after": v, "ran": False, "running": True, "output": "an update is already running"}
    try:
        return _update_locked(force)
    finally:
        _lock.release()


def _update_locked(force: bool) -> dict:
    before = version()
    try:
        fresh = time.time() - float(STAMP.read_text().strip()) < UPDATE_EVERY
    except (OSError, ValueError):
        fresh = False
    binary = accounts.claude_cli()
    if not binary or (fresh and not force):
        return {"before": before, "after": before, "ran": False, "output": ""}
    ok = False
    try:
        run = subprocess.run([binary, "update"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             timeout=UPDATE_TIMEOUT, stdin=subprocess.DEVNULL)
        ok, out = run.returncode == 0, run.stdout[-500:]
    except (OSError, subprocess.SubprocessError) as e:
        out = f"update failed: {e}"
    if not ok:
        log.warning("claude update failed (%s); downloading the release with resume", " ".join(out.split())[-200:])
        try:
            out = _install_slowly()
            ok = True
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
            out = f"{out}\nresumable download failed: {e}"
            log.warning("claude CLI stays on %s: %s", before, e)
    if ok:                      # a failed update is not "checked": the next round tries again and resumes
        STAMP.parent.mkdir(parents=True, exist_ok=True)
        STAMP.write_text(str(time.time()))
    after = version()
    log.info("claude update on this machine: %s -> %s (%s)", before, after, " ".join(out.split())[-200:])
    return {"before": before, "after": after, "ran": True, "output": out}


def _fetch(url: str) -> str:
    return subprocess.run(["curl", "-fsS", "-m", "60", url], capture_output=True, text=True, check=True).stdout


def _install_slowly() -> str:
    """Install the newest release over a slow line: resume the download until complete, check its sha256 against
    the release manifest, then switch the link. A partial file is kept, so a restart carries on from there."""
    if platform.system() != "Linux" or platform.machine() != "x86_64" or not LINK.is_symlink() \
            or VERSIONS not in Path(os.readlink(LINK)).parents:
        raise ValueError("not a native Linux x64 install")
    new = _fetch(f"{RELEASES}/latest").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", new):
        raise ValueError(f"unexpected release name {new[:40]!r}")
    if Path(os.readlink(LINK)).name == new:
        return f"already on {new}"
    want = json.loads(_fetch(f"{RELEASES}/{new}/manifest.json"))["platforms"]["linux-x64"]
    PARTS.mkdir(parents=True, exist_ok=True)
    part = PARTS / f"{new}.part"
    for old in PARTS.glob("*.part"):
        if old != part:
            old.unlink()
    end, error = time.time() + SLOW_DOWNLOAD_LIMIT, ""
    while (size := part.stat().st_size if part.exists() else 0) < want["size"]:
        if time.time() > end:
            raise ValueError(f"download at {size} of {want['size']} bytes, continues next time {error}".strip())
        run = subprocess.run(["curl", "-fsS", "-C", "-", "--speed-limit", "1000", "--speed-time", "60", "-m", "1800",
                              "-o", str(part), f"{RELEASES}/{new}/linux-x64/claude"],
                             capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if run.returncode:
            error = f"(curl exit {run.returncode}: {(run.stderr or '').strip()[-300:]})"
            if run.returncode not in CURL_RETRY:      # HTTP 404/403, disk full...: the same again for hours
                raise ValueError(f"download stopped at {size} of {want['size']} bytes {error}")
            time.sleep(10)
    with part.open("rb") as f:
        got = hashlib.file_digest(f, "sha256").hexdigest()
    if got != want["checksum"]:
        part.unlink()
        raise ValueError(f"checksum of {new} does not match the release manifest")
    part.chmod(0o755)
    os.replace(part, VERSIONS / new)
    tmp = LINK.with_name("claude.jarvis-new")
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(VERSIONS / new)
    os.replace(tmp, LINK)
    return f"installed {new} by resumable download"


def keep_current(interval: int = UPDATE_EVERY) -> threading.Thread:
    """Background thread: update now (if due) and then every `interval` seconds."""
    def loop() -> None:
        while True:
            try:
                update()
            except Exception:
                log.exception("claude update check failed")
            time.sleep(interval)
    t = threading.Thread(target=loop, name="claude-update", daemon=True)
    t.start()
    return t


def model_mismatch(requested: str, reported: str) -> str:
    """'' when the run's model is the one asked for, else a plain sentence saying what differed."""
    norm = lambda s: re.sub(r"\[.*?\]$", "", (s or "").strip())
    if not requested or not reported or norm(requested) == norm(reported):
        return ""
    return f"asked for {norm(requested)} but the CLI ran {norm(reported)}"


def init_warning(requested: str, event: dict, host: str) -> str:
    """The visible warning for a worker's stream-json init line that names another model than requested, else ''."""
    wrong = model_mismatch(requested, event.get("model", ""))
    if not wrong:
        return ""
    return f"⚠️ Wrong model: {wrong} (CLI {event.get('claude_code_version', '?')} on {host})"
