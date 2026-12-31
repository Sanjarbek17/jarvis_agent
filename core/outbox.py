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
import re
import time
import uuid
from pathlib import Path

from .paths import VAR

HERE = Path(__file__).parent.parent
PROJECTS_FILE = HERE / "config" / "projects.json"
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


def _projects_data(projects_file: Path | None = None) -> dict[str, dict]:
    """Read projects.json using stdlib only so external scripts can import outbox cheaply."""
    target = projects_file or PROJECTS_FILE
    try:
        data = json.loads(target.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _stopped_reason(val) -> str:
    if not val:
        return ""
    return (val.strip() or "stopped") if isinstance(val, str) else "stopped"


def stopped_projects(projects_file: Path | None = None) -> dict[str, dict]:
    """Return {project_name: config_dict} for every project marked stopped in projects.json."""
    return {
        name: info
        for name, info in _projects_data(projects_file).items()
        if isinstance(info, dict) and info.get("stopped")
    }


def project_stopped(project: str, projects_file: Path | None = None) -> str:
    """Why `project` is stopped ("" = active or unknown); case-insensitive."""
    want = project.strip().lower()
    if not want:
        return ""
    for name, info in _projects_data(projects_file).items():
        if name.lower() == want and isinstance(info, dict):
            return _stopped_reason(info.get("stopped"))
    return ""


def _project_tokens(name: str, info: dict) -> tuple[set[str], set[str]]:
    """Return (phrase_tokens, key_prefixes) identifying a project in alert text or outbox keys."""
    low = name.strip().lower()
    phrases = {
        low,
        re.sub(r"[^a-z0-9]+", "-", low).strip("-"),
        re.sub(r"[^a-z0-9]+", "_", low).strip("_"),
    }
    for folder in info.get("folders") or []:
        base = Path(str(folder)).name.strip().lower()
        if base:
            phrases.add(base)
            phrases.add(base.replace("_", "-"))
    phrases = {p for p in phrases if len(p) >= 4}
    key_prefixes = set(phrases)
    words = re.findall(r"[a-z0-9]+", low)
    if words and len(words[0]) >= 4:
        first = words[0]
        for suffix in ("backup", "uptime", "monitor", "watchdog"):
            key_prefixes.add(f"{first}-{suffix}")
            key_prefixes.add(f"{first}_{suffix}")
    return phrases, key_prefixes


def _is_backup_or_alert(note: dict) -> bool:
    kind = str(note.get("kind") or "").strip().lower()
    if kind in ("backup", "backup_alert", "alert", "monitor"):
        return True
    key_l = str(note.get("key") or "").lower()
    if "backup" in key_l or "uptime" in key_l or key_l.endswith("-alert"):
        return True
    text = f"{note.get('text') or ''}\n{note.get('caption') or ''}"
    text_l = text.lower()
    if re.search(r"\bbackups?\b", text_l) and (
        "⚠️" in text
        or any(tok in text_l for tok in (
            "could not", "failed", "failure", "error", "unreachable", "stopped",
            "no database backup", "hours old", "alert",
        ))
    ):
        return True
    if "⚠️" in text and any(tok in text_l for tok in ("uptime", "is down", "no answer", "unreachable")):
        return True
    return False


def suppressed_for_stopped_project(note: dict, projects_file: Path | None = None) -> tuple[str, str] | None:
    """Return (project_name, reason) if this outbox note belongs to a stopped project and must not be sent."""
    if note.get("delete_key") and not note.get("text") and not note.get("file") and not note.get("files"):
        return None
    proj = str(note.get("project") or "").strip()
    if proj:
        for name, info in _projects_data(projects_file).items():
            if name.lower() == proj.lower() and isinstance(info, dict):
                why = _stopped_reason(info.get("stopped"))
                return (name, why) if why else None
        return None
    if not _is_backup_or_alert(note):
        return None
    key_l = str(note.get("key") or "").lower()
    haystack = f"{note.get('text') or ''}\n{note.get('caption') or ''}\n{key_l}".lower()
    for name, info in stopped_projects(projects_file).items():
        phrases, key_prefixes = _project_tokens(name, info)
        if any(kp in key_l for kp in key_prefixes) or any(
            re.search(rf"(?<![a-z0-9]){re.escape(ph)}(?![a-z0-9])", haystack) for ph in phrases
        ):
            return name, _stopped_reason(info.get("stopped"))
    return None


def send(text: str = "", file: str | Path = "", caption: str = "", key: str = "",
         delete_key: str = "", document: bool = False, whoami: bool = False, accept_login: bytes = b"",
         wait: float = 120, app: bool = False, chat: str = "", announce: dict | None = None,
         spambot: bool = False, to: int | str = 0, project: str = "", kind: str = "",
         flat: dict | None = None, ticket: str = "", files: list[str | Path] | tuple[str | Path, ...] = (), *, text_to: str = "") -> dict:
    """Queue a message for Jarvis to send to Sanjar (or another recipient) and wait for the result.
    to: recipient (user ID, chat ID, or username); defaults to 0 (sends to Sanjar/owner_id).
    key: name this message; a later message with the same key replaces it (old one deleted).
    delete_key: just delete the message saved under that key.
    whoami: also return the Jarvis account as "me": {"id", "username"}.
    accept_login: a QR login token; Jarvis approves it, like scanning it on a logged-in phone.
    app: the file also shows in the Jarvis app and website, in app chat `chat` or else in Updates.
    announce: {"chat", "text", "file"} - one post in an approved group (core/announce.py); spambot: ask @SpamBot.
    project/kind: optional project and job kind (e.g. "backup", "backup_alert"); stopped projects are suppressed.
    flat: optional flat metadata dict (key, link, place) for client media reply tracking.
    files: optional sequence of file paths to send together as one grouped album.
    text_to: a person's name or @username: Jarvis finds them in its own contacts/chats and sends `text` from its own
    account like the send_text tool (the answer comes back as "reply"; several matches = nothing sent, ticket 4261babc).
    Returns {"ok": bool, ...}."""
    file_list = [str(Path(f).resolve()) for f in (files or ()) if f]
    resolved_file = str(Path(file).resolve()) if file else ""
    if resolved_file and file_list and resolved_file not in file_list:
        file_list = [resolved_file, *file_list]
    note = {"text": text, "file": "" if file_list else resolved_file, "caption": caption,
            "key": key, "delete_key": delete_key, "document": document, "whoami": whoami,
            "accept_login": base64.b64encode(accept_login).decode(), "app": app, "chat": chat,
            "announce": announce, "spambot": spambot, "to": to}
    if text_to:
        note["text_to"] = text_to
    if file_list:
        note["files"] = file_list
    if project:
        note["project"] = project
    if kind:
        note["kind"] = kind
    if flat:
        note["flat"] = flat
    if ticket:
        note["ticket"] = ticket
    if suppressed := suppressed_for_stopped_project(note):
        proj, why = suppressed
        log.info("outbox send suppressed: %s is stopped (%s)", proj, why)
        return {"ok": True, "suppressed": True, "project": proj, "reason": why}
    from . import relay
    if url := relay.target_retrying():          # this node doesn't run Jarvis (e.g. the Mac as a standby): the one that does sends it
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
    for i, path in enumerate(note.get("files") or ()):
        if path:
            paths[f"files:{i}"] = path
    total_bytes = 0
    for slot, path in paths.items():
        if not path:
            continue
        p = Path(path)
        if not p.is_file():
            return {"ok": False, "error": f"No such file: {p}"}
        size = p.stat().st_size
        total_bytes += size
        if size > RELAY_MAX or total_bytes > RELAY_MAX:
            return {"ok": False, "error": f"{p.name} is {size // 2**20} MB: too big to pass to the "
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


def fetch_post(link: str, out: str | Path, wait: float = 1800) -> dict:
    """Ask the running Jarvis to download the media of a public t.me/<channel>/<number> post into `out` (ticket 331f526e).
    Read-only. Returns {"ok", "path", "size", "sha256", "name"} or {"ok": False, "error", "size"?} (size also when refused)."""
    from . import postfetch, relay
    note = {"fetch_post": str(link)}
    if postfetch.parse_link(link) is None:
        return {"ok": False, "error": "Only public channel post links like t.me/<channel>/<number> are accepted."}
    url = relay.target_retrying()
    if url:
        res = relay.post(url, "/relay/outbox", {"note": note}, timeout=60)
        if not res.get("ok"):
            return res
        name, end, result = res["name"], time.monotonic() + wait, None
        while time.monotonic() < end and result is None:
            time.sleep(2)
            st = relay.post(url, "/relay/outbox/result", {"name": name}, timeout=30)
            if st.get("done"):
                result = st.get("result") or {"ok": False, "error": "empty result"}
        if result is None:
            return {"ok": False, "error": "Jarvis didn't finish the download in time"}
        if not result.get("ok"):
            return result
        pulled = postfetch.pull(lambda off: relay.post(url, "/relay/outbox/fetch_part", {"name": result["post_name"], "offset": off}, timeout=120),
                                result, out)
        if pulled.get("ok"):
            relay.post(url, "/relay/outbox/fetch_done", {"name": result["post_name"]}, timeout=30)
        return pulled
    name = drop(note)
    result = wait_done(name, wait)
    if not result.get("ok"):
        return result
    pulled = postfetch.pull(lambda off: postfetch.part(result["post_name"], off), result, out)
    if pulled.get("ok"):
        postfetch.forget(result["post_name"])
    return pulled


def accept_relayed(body: dict) -> dict:
    """The node agent's side of _send_there: save the files here and queue the note for this node's Jarvis."""
    note = dict(body.get("note") or {})
    folder = VAR / "outbox_relayed" / uuid.uuid4().hex[:10]
    for old in (VAR / "outbox_relayed").glob("*") if (VAR / "outbox_relayed").is_dir() else []:
        if time.time() - old.stat().st_mtime > 2 * 86400:            # sent long ago
            for f in old.glob("*"):
                f.unlink(missing_ok=True)
            old.rmdir()
    relayed_files: dict[int, str] = {}
    for slot, f in (body.get("files") or {}).items():
        name = Path(str(f.get("name") or "file")).name or "file"
        folder.mkdir(parents=True, exist_ok=True)
        if slot.startswith("files:"):
            idx = int(slot.split(":", 1)[1])
            sub = folder / str(idx)
            sub.mkdir(parents=True, exist_ok=True)
            dst = sub / name
            dst.write_bytes(base64.b64decode(f.get("b64") or ""))
            relayed_files[idx] = str(dst)
            continue
        dst = folder / name
        dst.write_bytes(base64.b64decode(f.get("b64") or ""))
        if slot == "file":
            note["file"] = str(dst)
        elif slot == "announce" and isinstance(note.get("announce"), dict):
            note["announce"] = {**note["announce"], "file": str(dst)}
    if relayed_files:
        note["files"] = [relayed_files[i] for i in sorted(relayed_files)]
    return {"ok": True, "name": drop(note)}


async def _fetch_post_task(tg, claimed: Path, link: str) -> None:
    from . import postfetch
    try:
        result = await postfetch.fetch(tg, link, claimed.stem)
    except Exception as e:
        log.warning("fetching %s failed: %r", link, e)
        result = {"ok": False, "error": repr(e)[:300]}
    tmp = claimed.with_suffix(".tmp")
    tmp.write_text(json.dumps(result))
    tmp.rename(claimed.with_suffix(".done"))         # appears complete, never half-written
    claimed.unlink(missing_ok=True)


async def run(tg, owner_id: int, on_file=None, on_text=None) -> None:
    """Inside Jarvis: send whatever scripts queued, to Sanjar or the given recipient. on_file(path, caption, chat): also
    called for files marked `app`; its failure doesn't fail the send."""
    OUTBOX.mkdir(parents=True, exist_ok=True)
    keyed: dict[str, object] = {}                    # key -> sent message
    fetching: set = set()                            # background post downloads (ticket 331f526e)
    for left in OUTBOX.glob("*.claimed"):            # a restart killed these downloads half way
        left.with_suffix(".tmp").write_text(json.dumps({"ok": False, "error": "Jarvis restarted during the download; ask again"}))
        left.with_suffix(".tmp").rename(left.with_suffix(".done"))
        left.unlink(missing_ok=True)
    try:
        from . import postfetch
        postfetch.sweep()
    except Exception:
        log.exception("sweeping fetched posts failed")
    while True:
        for f in sorted(OUTBOX.glob("*.json")):
            result: dict = {"ok": True}
            try:
                note = json.loads(f.read_text())
                if note.get("fetch_post"):           # slow: runs on its own so messages to Sanjar aren't held up
                    claimed = f.with_suffix(".claimed")
                    f.rename(claimed)                # claimed before anything else: the loop never starts it twice
                    task = asyncio.create_task(_fetch_post_task(tg, claimed, str(note["fetch_post"])))
                    fetching.add(task)
                    task.add_done_callback(fetching.discard)
                    continue
                if suppressed := suppressed_for_stopped_project(note):
                    proj, why = suppressed
                    log.info("outbox note %s suppressed: %s is stopped (%s)", f.name, proj, why)
                    result = {"ok": True, "suppressed": True, "project": proj, "reason": why}
                    f.with_suffix(".done").write_text(json.dumps(result))
                    f.unlink(missing_ok=True)
                    continue
                from . import upwork_bot         # lazy: this module stays cheap for scripts
                if note.get("text") and upwork_bot.token() and upwork_bot.is_notice(note):   # ticket 4310496f
                    result["message_id"] = await upwork_bot.send_notice(note["text"])
                    f.with_suffix(".done").write_text(json.dumps(result)); f.unlink(missing_ok=True)
                    continue
                if note.get("text") and upwork_bot.token() and upwork_bot.is_continuation(note):
                    result["message_id"] = await upwork_bot.send_more(note["text"])
                    f.with_suffix(".done").write_text(json.dumps(result)); f.unlink(missing_ok=True)
                    continue
                if note.get("text_to"):      # ticket 4261babc: text a named person from Jarvis's account, never to Sanjar
                    if on_text:
                        result = {"ok": True, "reply": await on_text(note["text_to"], note.get("text") or "")}
                    else:
                        result = {"ok": False, "error": "texting by name not available"}
                    f.with_suffix(".done").write_text(json.dumps(result)); f.unlink(missing_ok=True)
                    continue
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
                media_files = [str(p) for p in (note.get("files") or []) if p]
                if not media_files and note.get("file"):
                    media_files = [str(note["file"])]
                if media_files:
                    cap = (note.get("caption") or "")[:1000]
                    as_doc = bool(note.get("document"))
                    if len(media_files) == 1:
                        msg = await tg.send_file(dest, media_files[0], caption=cap, force_document=as_doc)
                    else:
                        try:
                            msg = await tg.send_file(dest, media_files, caption=cap, force_document=as_doc)
                        except Exception as album_err:
                            log.warning("outbox album send failed (%r), retrying individual files", album_err)
                            sent_msgs = []
                            for idx, mf in enumerate(media_files):
                                m = await tg.send_file(dest, mf, caption=cap if idx == 0 else "", force_document=as_doc)
                                if isinstance(m, list):
                                    sent_msgs.extend(m)
                                elif m is not None:
                                    sent_msgs.append(m)
                            msg = sent_msgs or None
                    if note.get("ticket"):       # the finish report must not repeat these (ticket 6a72603f)
                        try:
                            from . import reports
                            reports.note_files(note["ticket"], note.get("chat") or "")
                        except Exception:
                            log.exception("noting the files of %s failed", note["ticket"])
                    if note.get("app") and on_file:
                        for mf in media_files:
                            try:
                                await on_file(mf, note.get("caption") or "", note.get("chat") or "")
                            except Exception:
                                log.exception("showing %s in the app failed", mf)
                elif note.get("text"):
                    msg = await tg.send_message(dest, note["text"][:4000], link_preview=False)
                else:
                    msg = None
                if msg is not None and note.get("key"):
                    keyed[note["key"]] = msg
                if msg is not None:
                    sent_items = msg if isinstance(msg, list) else [msg]
                    if sent_items and getattr(sent_items[0], "id", None) is not None:
                        result["message_id"] = sent_items[0].id
                    try:
                        from . import aptclient
                        aptclient.record_outbox_sent(note, dest, sent_items)
                    except Exception:
                        log.debug("aptclient outbox tracking failed", exc_info=True)
            except Exception as e:
                log.warning("outbox note %s failed: %r", f.name, e)
                result = {"ok": False, "error": repr(e)[:300]}
            f.with_suffix(".done").write_text(json.dumps(result))
            f.unlink(missing_ok=True)
        await asyncio.sleep(0.5)
