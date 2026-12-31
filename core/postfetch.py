"""Download the media of a public Telegram channel post for a script (ticket 331f526e).

Read-only: it reads one message of a public broadcast channel (`tg.get_messages`), never joins, posts or marks
anything as read. Jarvis's outbox starts it as a background task; the file stays in var/fetched_posts/<note>/ until
the asking script has picked it up (in parts, see part()) or two days passed.
"""
import hashlib
import re
import shutil
import time
from pathlib import Path

from .paths import VAR

FETCHED = VAR / "fetched_posts"
MAX_BYTES = 500 * 1024 * 1024
MIN_FREE_AFTER = 2 * 1024 ** 3          # keep at least this much disk free after the download
PART = 8 * 1024 * 1024
KEEP_SECONDS = 2 * 86400

_LINK = re.compile(r"^(?:https?://)?(?:www\.)?t\.me/([A-Za-z][A-Za-z0-9_]{3,31})/(\d{1,12})/?(?:\?[^#]*)?$")
_NAME = re.compile(r"^\d+\.\d+-[0-9a-f]{6}$")


def parse_link(link: str) -> tuple[str, int] | None:
    """(username, message id) of t.me/<username>/<number>; None for anything else (t.me/c/..., invites, +hash, s/...)."""
    m = _LINK.match((link or "").strip())
    if not m or m.group(1).lower() in ("c", "s", "joinchat", "addlist", "share", "proxy"):
        return None
    return m.group(1), int(m.group(2))


def _mb(n: int) -> str:
    return f"{n / 2**20:.1f} MB"


def sweep(now: float | None = None) -> None:
    """Remove fetched folders nobody picked up for two days."""
    now = now or time.time()
    for old in FETCHED.glob("*") if FETCHED.is_dir() else []:
        if now - old.stat().st_mtime > KEEP_SECONDS:
            shutil.rmtree(old, ignore_errors=True)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


async def fetch(tg, link: str, note_name: str, max_bytes: int = MAX_BYTES) -> dict:
    """Result: {"ok", "name", "size", "sha256", "post_name", "mime"} or {"ok": False, "error", "size"?}."""
    parsed = parse_link(link)
    if not parsed:
        return {"ok": False, "error": "Only public channel post links like t.me/<channel>/<number> are accepted."}
    if not _NAME.match(note_name):
        return {"ok": False, "error": "bad note name"}
    user, mid = parsed
    ent = await tg.get_entity(user)
    if not getattr(ent, "broadcast", False) or getattr(ent, "megagroup", False) or getattr(ent, "username", None) is None:
        return {"ok": False, "error": f"{user} is not a public broadcast channel."}
    msg = await tg.get_messages(ent, ids=mid)
    if not msg or not getattr(msg, "file", None) or not getattr(msg, "media", None):
        return {"ok": False, "error": f"Post {mid} of {user} has no media (or does not exist)."}
    size = int(getattr(msg.file, "size", 0) or 0)
    if size > max_bytes:
        return {"ok": False, "size": size, "error": f"The file is {_mb(size)}, over the {_mb(max_bytes)} limit."}
    FETCHED.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(FETCHED).free
    if free - size < MIN_FREE_AFTER:
        return {"ok": False, "size": size, "error": f"Not enough free disk ({_mb(free)} free) for a {_mb(size)} file."}
    folder = FETCHED / note_name
    folder.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[/\\:\x00]", "_", getattr(msg.file, "name", None) or f"{user}_{mid}{getattr(msg.file, 'ext', '') or ''}")
    if name in ("", ".", ".."):
        name = f"{user}_{mid}"
    dest = folder / name
    tmp = folder / "download.part"
    await tg.download_media(msg, file=str(tmp))
    if not tmp.is_file():
        return {"ok": False, "size": size, "error": "The download produced no file."}
    got = tmp.stat().st_size
    if size and got != size:
        tmp.unlink(missing_ok=True)
        return {"ok": False, "size": size, "error": f"Downloaded {got} bytes, expected {size}."}
    tmp.rename(dest)
    return {"ok": True, "post_name": note_name, "name": name, "size": got, "sha256": _sha256(dest),
            "mime": getattr(msg.file, "mime_type", "") or ""}


def _file_of(note_name: str) -> Path | None:
    """The fetched file of a note, found by name only (never by a path from the caller)."""
    if not _NAME.match(note_name or ""):
        return None
    folder = FETCHED / note_name
    files = [p for p in folder.glob("*") if p.is_file() and p.name != "download.part"] if folder.is_dir() else []
    return files[0] if files else None


def part(note_name: str, offset: int, length: int = PART) -> dict:
    """One part of a fetched file: {"ok", "b64", "offset", "size", "eof"} (base64 keeps it JSON)."""
    import base64
    p = _file_of(note_name)
    if p is None:
        return {"ok": False, "error": "no such fetched file"}
    size = p.stat().st_size
    try:
        offset = int(offset)
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad offset"}
    if offset < 0 or offset > size:
        return {"ok": False, "error": "bad offset"}
    length = max(1, min(int(length or PART), PART))
    with open(p, "rb") as f:
        f.seek(offset)
        data = f.read(length)
    return {"ok": True, "b64": base64.b64encode(data).decode(), "offset": offset, "size": size,
            "eof": offset + len(data) >= size}


def forget(note_name: str) -> dict:
    """Delete a fetched file after pickup."""
    if _NAME.match(note_name or ""):
        shutil.rmtree(FETCHED / note_name, ignore_errors=True)
    return {"ok": True}


def pull(read_part, result: dict, out: str | Path) -> dict:
    """Script side: assemble the parts read_part(offset) returns into `out`, check size and sha256, rename into place."""
    import base64
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".part")
    h = hashlib.sha256()
    offset, size = 0, int(result["size"])
    try:
        with open(tmp, "wb") as f:
            while offset < size:
                res = read_part(offset)
                if not res.get("ok"):
                    return {"ok": False, "error": res.get("error") or "part failed"}
                data = base64.b64decode(res["b64"])
                if not data or res.get("offset") != offset:
                    return {"ok": False, "error": "parts out of order or empty"}
                f.write(data)
                h.update(data)
                offset += len(data)
        if offset != size or h.hexdigest() != result["sha256"]:
            return {"ok": False, "error": "the downloaded file failed its size/checksum check"}
        tmp.rename(out)
    finally:
        tmp.unlink(missing_ok=True)
    return {"ok": True, "path": str(out), "size": size, "sha256": result["sha256"], "name": result.get("name", "")}
