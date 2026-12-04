"""A local outbox: scripts send Sanjar messages and files through the running Jarvis.

Why: a script that opens a *copy* of Jarvis's Telegram session uses the same auth key, and
Telegram then delivers new messages to that copy instead of to Jarvis. While the script runs,
Jarvis is deaf (seen during the QR re-login: no replies until the script was stopped).
So scripts drop a JSON note in var/outbox/; Jarvis sends it within a second with its own
connection and writes a `.done` note back. Only when Jarvis isn't running may a script connect
directly (nothing to collide with then).

This module has no Jarvis imports, so scripts can use it cheaply.
"""
import asyncio
import base64
import fcntl
import json
import logging
import time
import uuid
from pathlib import Path

from .paths import VAR

HERE = Path(__file__).parent.parent
OUTBOX = VAR / "outbox"
LOCK = VAR / "jarvis.lock"            # held by the running Jarvis (single-instance lock)
SECRET_2FA = VAR / "state" / "tg_2fa_pending"   # /2fa <password> lands here for a waiting login
WANT_2FA = VAR / "state" / "tg_2fa_wanted"      # a login is waiting; /2fa is refused without it

log = logging.getLogger("jarvis.outbox")


def jarvis_running() -> bool:
    """True if a Jarvis process holds the single-instance lock."""
    if not LOCK.exists():
        return False
    with open(LOCK) as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
        return False


def send(text: str = "", file: str | Path = "", caption: str = "", key: str = "",
         delete_key: str = "", document: bool = False, whoami: bool = False, accept_login: bytes = b"",
         wait: float = 120, app: bool = False, chat: str = "", announce: dict | None = None,
         spambot: bool = False, to: int | str = 0) -> dict:
    """Queue a message for Jarvis to send to Sanjar (or another recipient) and wait for the result.
    to: recipient (user ID, chat ID, or username); defaults to 0 (sends to Sanjar/owner_id).
    key: name this message; a later message with the same key replaces it (old one deleted).
    delete_key: just delete the message saved under that key.
    whoami: also return the Jarvis account as "me": {"id", "username"}.
    accept_login: a QR login token; Jarvis approves it, like scanning it on a logged-in phone.
    app: the file also shows in the Jarvis app and website, in app chat `chat` or else in Updates.
    announce: {"chat", "text", "file"} - one post in an approved group (core/announce.py); spambot: ask @SpamBot.
    Returns {"ok": bool, ...}."""
    note = {"text": text, "file": str(Path(file).resolve()) if file else "", "caption": caption,
            "key": key, "delete_key": delete_key, "document": document, "whoami": whoami,
            "accept_login": base64.b64encode(accept_login).decode(), "app": app, "chat": chat,
            "announce": announce, "spambot": spambot, "to": to}
    from . import relay
    if url := relay.target():          # this node doesn't run Jarvis (e.g. the Mac as a standby): the one that does sends it
        return _send_there(url, note, wait)
    return wait_done(drop(note), wait)


def drop(note: dict) -> str:
    """Put a note in the outbox for the running Jarvis; returns its name (for wait_done)."""
    OUTBOX.mkdir(parents=True, exist_ok=True)
    name = f"{time.time():.6f}-{uuid.uuid4().hex[:6]}"
    tmp = OUTBOX / f"{name}.tmp"
    tmp.write_text(json.dumps(note, ensure_ascii=False))
    tmp.rename(OUTBOX / f"{name}.json")            # appears complete, never half-written
    return name


def result_of(name: str) -> dict | None:
    """The result Jarvis wrote for a note, once (it's removed when read); None while it isn't sent yet."""
    done = OUTBOX / f"{Path(name).name}.done"
    if not done.exists():
        return None
    result = json.loads(done.read_text())
    done.unlink(missing_ok=True)
    return result


def wait_done(name: str, wait: float = 120) -> dict:
    end = time.monotonic() + wait
    while time.monotonic() < end:
        if (result := result_of(name)) is not None:
            return result
        time.sleep(0.3)
    return {"ok": False, "error": "Jarvis didn't pick it up in time"}


RELAY_MAX = 95 * 1024 * 1024        # Cloudflare takes at most 100 MB per request


def _send_there(url: str, note: dict, wait: float) -> dict:
    """The note, with its files' bytes, to the node agent of the node running Jarvis; then wait for its result."""
    from . import relay
    body: dict = {"note": dict(note), "files": {}}
    paths = {"file": note.get("file") or "", "announce": (note.get("announce") or {}).get("file") or ""}
    for slot, path in paths.items():
        if not path:
            continue
        p = Path(path)
        if not p.is_file():
            return {"ok": False, "error": f"No such file: {p}"}
        if p.stat().st_size > RELAY_MAX:
            return {"ok": False, "error": f"{p.name} is {p.stat().st_size // 2**20} MB: too big to pass to the "
                                         "node running Jarvis (95 MB at most)"}
        body["files"][slot] = {"name": p.name, "b64": base64.b64encode(p.read_bytes()).decode()}
    res = relay.post(url, "/relay/outbox", body, timeout=max(60.0, wait))
    if not res.get("ok"):
        return res
    end = time.monotonic() + wait
    while time.monotonic() < end:
        time.sleep(1)
        st = relay.post(url, "/relay/outbox/result", {"name": res["name"]}, timeout=30)
        if st.get("done"):
            return st.get("result") or {"ok": False, "error": "empty result"}
    return {"ok": False, "error": "Jarvis didn't pick it up in time"}


def accept_relayed(body: dict) -> dict:
    """The node agent's side of _send_there: save the files here and queue the note for this node's Jarvis."""
    note = dict(body.get("note") or {})
    folder = VAR / "outbox_relayed" / uuid.uuid4().hex[:10]
    for old in (VAR / "outbox_relayed").glob("*") if (VAR / "outbox_relayed").is_dir() else []:
        if time.time() - old.stat().st_mtime > 2 * 86400:            # sent long ago
            for f in old.glob("*"):
                f.unlink(missing_ok=True)
            old.rmdir()
    for slot, f in (body.get("files") or {}).items():
        name = Path(str(f.get("name") or "file")).name or "file"
        folder.mkdir(parents=True, exist_ok=True)
        dst = folder / name
        dst.write_bytes(base64.b64decode(f.get("b64") or ""))
        if slot == "file":
            note["file"] = str(dst)
        elif slot == "announce" and isinstance(note.get("announce"), dict):
            note["announce"] = {**note["announce"], "file": str(dst)}
    return {"ok": True, "name": drop(note)}


async def run(tg, owner_id: int, on_file=None) -> None:
    """Inside Jarvis: send whatever scripts queued, to Sanjar or the given recipient. on_file(path, caption, chat): also
    called for files marked `app`; its failure doesn't fail the send."""
    OUTBOX.mkdir(parents=True, exist_ok=True)
    keyed: dict[str, object] = {}                    # key -> sent message
    while True:
        for f in sorted(OUTBOX.glob("*.json")):
            result: dict = {"ok": True}
            try:
                note = json.loads(f.read_text())
                if note.get("accept_login"):
                    from telethon.tl.functions.auth import AcceptLoginTokenRequest
                    await tg(AcceptLoginTokenRequest(base64.b64decode(note["accept_login"])))
                if note.get("announce"):             # ticket ee89e121: one approved post in another group
                    from . import announce
                    a = note["announce"]
                    result = await announce.post(tg, a.get("chat", ""), a.get("text", ""), a.get("file", ""))
                    f.with_suffix(".done").write_text(json.dumps(result)); f.unlink(missing_ok=True)
                    continue
                if note.get("spambot"):
                    from . import announce
                    result = await announce.spambot_check(tg)
                    f.with_suffix(".done").write_text(json.dumps(result)); f.unlink(missing_ok=True)
                    continue
                if note.get("whoami"):
                    me = await tg.get_me()
                    result["me"] = {"id": me.id, "username": me.username}
                for k in (note.get("delete_key"), note.get("key")):
                    if k and k in keyed:             # replacing or deleting a keyed message
                        old = keyed.pop(k)
                        try:
                            await old.delete()
                        except Exception:
                            pass
                raw_to = note.get("to")
                if raw_to:
                    dest = int(raw_to) if str(raw_to).lstrip("-").isdigit() else raw_to
                else:
                    dest = owner_id
                if note.get("file"):
                    msg = await tg.send_file(dest, note["file"], caption=(note.get("caption") or "")[:1000],
                                             force_document=bool(note.get("document")))
                    if note.get("app") and on_file:
                        try:
                            await on_file(note["file"], note.get("caption") or "", note.get("chat") or "")
                        except Exception:
                            log.exception("showing %s in the app failed", note["file"])
                elif note.get("text"):
                    msg = await tg.send_message(dest, note["text"][:4000], link_preview=False)
                else:
                    msg = None
                if msg is not None and note.get("key"):
                    keyed[note["key"]] = msg
                if msg is not None:
                    result["message_id"] = msg.id
            except Exception as e:
                log.warning("outbox note %s failed: %r", f.name, e)
                result = {"ok": False, "error": repr(e)[:300]}
            f.with_suffix(".done").write_text(json.dumps(result))
            f.unlink(missing_ok=True)
        await asyncio.sleep(0.5)
