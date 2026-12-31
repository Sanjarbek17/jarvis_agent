"""The Jarvis Android app's server (ticket 27099a8a): projects, chats per project, text and voice
messages, and live calls, for Sanjar's phone on the home Wi-Fi.

Every request needs a login session: header "Authorization: Bearer <token>", or ?token=<token> on a
WebSocket. The app asks for a code (POST /api/login/start), Jarvis sends a 6-digit code to Sanjar's Telegram,
the app trades it for a long-lived session key (POST /api/login). Only its SHA-256 is stored
(var/state/app_sessions.json). POST /api/logout ends it. There is no built-in key: anything inside the APK
is readable by whoever has the file (ticket 31ed52a7).

    POST /api/login/start {device?}          sends a code to Sanjar's Telegram (rate-limited)
    POST /api/login {code, device?}          {token}: the session key; 5 wrong tries kill the code
    POST /api/logout                         ends the session in the Authorization header

    GET  /api/projects                       [{name, about}] ("General" first)
    GET  /api/projects/{name}/guide          {agents: {path, text}|null, skills: [{name, description}], note}; ?skill=X: {name, text}
    GET  /api/chats?project=X                that project's chats, newest first
    POST /api/chats {project, title?}        a new chat
    DELETE /api/chats/{id}                   deletes a chat and its messages (never "updates")
    POST /api/chats/{id}/move {project}      moves it to another project; messages and conversation stay
    GET  /api/chats/{id}/messages            [{role: "me"|"jarvis", text, ts, voice?}]
    POST /api/chats/{id}/messages {text, images?, reply_to?}  Jarvis's reply (waits for it); images: names from
                                             /api/uploads; reply_to: the "ts" of the message he's answering (ticket
                                             256550ce): Jarvis sees it quoted, the message keeps {"reply": quote}
    POST /api/uploads  (image body)          {name}: a photo Sanjar attaches (JPEG/PNG/WebP/HEIC/GIF, up to 20 MB),
                                             shrunk to IMAGE_MAX_PX JPEG; refused if it isn't an image
                                             decision: "approve"|"decline" taps the buttons of a message with "confirm": true
                                             (Jarvis's "do you understand?" reply); recorded once as its "decision" (ticket 66278e59)
    POST /api/chats/{id}/voice?reply_to=ts (audio body) {heard, reply}: transcribed like a Telegram voice note
    GET  /api/images/{name}                  an image named in a message's "images" list (JPEG/PNG)
    GET  /api/files/{name}                   a file from a message's "files" list [{name, title, size}]
    GET  /api/notifications?after=<ts>       {chat, items, replies}: replies = Jarvis's chat answers since ts
                                             {chat, chat_title, chat_project, text, ts} (ticket 8da9f61b); what Jarvis wrote first (ticket news, "needs
                                             you", the daily summary) since ts; the phone polls this
    GET  /api/board?project=X                {project, local, columns, tickets: [...]}: any board, Notion too
    POST /api/board {project, title, text, queue?}  a new ticket; {ticket}
    GET  /api/tickets/{ref}                  {ticket, text, log: [{at, line}], notion_url?}
    POST /api/tickets/{ref} {action, ...}    queue / unqueue / done / drop / delete / pause (a running ticket: worker
                                             stopped, off the queue, session kept; 409 if none runs) / edit {title?, text?, status?,
                                             sprint?} (edit: boards on the Mac only); {ticket}
    GET  /api/mac/screen?w=1280              the Mac's screen as JPEG; X-Mac-Width/X-Mac-Height: its size in points
    POST /api/mac/input {action, ...}        click {x,y,right?,double?} / move {x,y} / drag {x1,y1,x2,y2} / scroll {dy,x?,y?}
                                             / type {text} / key {key: "cmd+tab"} / wake
    WS   /api/mac/live?token=&w=1024&q=0.5   the fast way (ticket 18cf9c7b): binary messages are frames (4 bytes JSON
                                             length, {w, h, cx, cy}, JPEG), sent only when the picture changed; text
                                             messages {"t": "cursor"|"error"}. The phone sends {"t": "ack"} per frame,
                                             inputs as above plus down / drag / up {x, y} to drag
    GET  /api/app/latest                     {version_code, version_name, size_bytes, sha256, notes}: the newest published
                                             Jarvis APK (scripts/publish_app.py); 204 when none. The app updates itself
    GET  /api/app/apk                        that APK
    POST /api/accounts/switch {account?|engine?}  switches account / engine like the chat commands; {reply, ok}
    GET  /api/workers                        {count, workers: [{project, ref, title, url, started, step,
                                             active}], waiting}: the ticket workers running right now
    GET  /api/employees/{id}/history         {tickets: [{ref, project, title, jarvis, status, edited}]} newest first
    GET  /api/story/{ref}                    {story: {steps: [{ref, employee, jarvis, summary, pictures, decisions...}]} | null}
    GET  /api/shots/{ref}/{name}             a picture saved in var/shots/<ref>/
    GET  /api/reviews                        {reviews: [{ref, project, title, kind: review|check, at, result: clean|problems|unknown,
                                             findings, partial}]} newest first: the Code Reviewer's finished reviews
    GET  /api/reviews/{ref}                  one review with its full `report` text
    GET  /api/employees/{id}                 {id, name, job, rules, skills: {own, note}, memory: {general, projects: [{project, text}]}}
    GET  /api/employees                      {employees: [{id, name, job, state: busy|idle, project, ticket, title, step,
                                             plain_step, started, host, also?}], busy, idle, at}: who works on what
                                             (format: docs/EMPLOYEES.md); /api/workers rows also carry `employee`
    WS   /api/call?token=&chat=              a live call: phone sends 48 kHz mono s16 PCM, gets
                                             24 kHz mono s16 PCM back; text frames are transcript
                                             lines {"who", "text"}

The website (web/, ticket: website) is served from here too, so the app and the site share this one
backend: GET / and its few files need no login, everything they do goes through the /api routes above
with a login session.

Each chat is its own Claude conversation (resumed by session id, stopped when idle), told which
project it is about, so Sanjar doesn't have to say it. Chats live in var/state/app_chats/.

"Notifications" is the same conversation as Telegram: same brain, and what is said on one side
shows on the other (commands like /status and /2fa stay on Telegram; shared commands like
/help, /engine, /switch, /claude, /gemini, /account work in both Telegram and app/website chats).
Whatever Jarvis tells Sanjar on its own (push()) also lands in the "Notifications" chat (ticket
e028892d); the app polls /api/notifications and shows a phone notification, no Google services needed.
"""
import asyncio
import contextlib
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Awaitable, Callable

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from . import accounts, answering, employees, projectguide, reviewlog, board, chatcmd, cluster, livestats, localboard, macremote, origin, story, tickettext, usagewatch, workerview
from .brain import Brain, is_silent
from .config import IS_MAC, NODE_NAME, PROJECTS, SHOTS, STATE, reload_projects
from .voice import TranscriptionFailed, transcribe_audio

log = logging.getLogger("jarvis.app")
PORT = 8790
CHATS = STATE / "app_chats"
IMAGES = STATE / "app_images"          # screenshots and photos shown in app chats (ticket 546d965e)
IMAGE_MAX_PX = 1280                    # longest side: plenty for a phone, small over mobile data
_IMAGE_NAME = re.compile(r"^[0-9a-f]{16}\.(jpg|png|webp|gif)$")
RELEASES = STATE / "app_release"      # the newest Jarvis APK + latest.json, from scripts/publish_app.py (ticket 50b087e6)
FILES = STATE / "app_files"            # copies of what send_file.py sends, for the app and the website
FILE_MAX = 500_000_000                 # bigger ones stay on Telegram only
FILE_KEEP = cluster.APP_FILES_KEEP      # the node sync skips them from then on too
_FILE_NAME = re.compile(r"^[0-9a-f]{16}(\.[A-Za-z0-9]{1,8})?$")
UPLOAD_MAX = 20_000_000                # an attached photo (ticket 5d5a2c64)
UPLOADS_PER_MESSAGE = 10
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".heic"}
SESSIONS = STATE / "app_sessions.json"
SESSION_REVOKED_KEEP_DAYS = 90
_sessions_lock = threading.Lock()
CODE_TTL = 5 * 60                      # a login code works this long
CODE_TRIES = 5                         # wrong guesses before the code is dropped
CODE_GAP = 60                          # at most one code a minute...
CODES_PER_HOUR = 5                     # ...and this many an hour
IDLE_STOP = 15 * 60                    # stop a chat's Claude process after this long unused
GENERAL = "General"
UPDATES_TITLE = "Notifications"
UPDATES = "updates"                    # chat id of "Notifications", the same conversation as Telegram
KEEP_UPDATES = 300
WEB = Path(__file__).resolve().parent.parent / "web"
WEB_FILES = {"": "index.html", "app.js": "app.js", "style.css": "style.css",   # only these are served
             "mic-worklet.js": "mic-worklet.js", "icon.svg": "icon.svg"}
WEB_FILES.update({f"avatars/{p.name}": f"avatars/{p.name}" for p in sorted((WEB / "avatars").glob("*.svg"))})  # employee pictures (ticket c9d74ae7)
WEB_HEADERS = {
    "Cache-Control": "no-cache",        # a new version shows on the next load
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "microphone=(self)",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' blob:; "
                               "connect-src 'self'; media-src blob:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
}

_brains: dict[str, tuple[Brain, float]] = {}   # chat id -> (brain, last used)
_thinking: dict[str, dict] = {}                # chat id -> {"started": float, "step": str, "steps": list[str]}
start_call: Callable[[WebSocket, dict], Awaitable[None]] | None = None   # set by jarvis.py
runner_pause: Callable[[str], bool] | None = None                        # set by jarvis.py (runner.pause_ticket)
worker_status: Callable[[], dict] | None = None                          # set by jarvis.py (runner.snapshot)
send_code: Callable[[str], Awaitable] | None = None                      # set by jarvis.py: text to Sanjar's Telegram
main_brain: Brain | None = None                                          # set by jarvis.py: the Telegram conversation
tell_telegram: Callable[[str], Awaitable] | None = None                  # set by jarvis.py: text to Sanjar's Telegram

_code: dict = {}                       # the one pending login code: {hash, until, tries}
_code_times: list[float] = []          # when codes were sent (rate limit)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def public(req) -> bool:
    """Came in through the Cloudflare tunnel (Cloudflare always sets this header; LAN requests don't have it)."""
    return bool(req.headers.get("cf-connecting-ip"))


def _client(req) -> str:
    return req.headers.get("cf-connecting-ip") or (req.client.host if req.client else "?")


def _as_float(val) -> float:
    try:
        n = float(val)
        return n if math.isfinite(n) else 0.0
    except (TypeError, ValueError):
        return 0.0


@contextlib.contextmanager
def _locked_sessions(path: Path | None = None):
    dst = path or SESSIONS
    dst.parent.mkdir(parents=True, exist_ok=True)
    lock_path = dst.with_name(f".{dst.name}.lock")
    with _sessions_lock:
        with open(lock_path, "a+") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                yield dst
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)


def _load_session_store(path: Path | None = None) -> dict:
    dst = path or SESSIONS
    try:
        data = json.loads(dst.read_text())
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _extract_sessions(store: dict) -> dict[str, dict]:
    return {
        k: dict(v)
        for k, v in store.items()
        if isinstance(k, str) and not k.startswith("_") and isinstance(v, dict)
    }


def _extract_revoked(store: dict) -> dict[str, float]:
    raw = store.get("_revoked")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, float] = {}
    for k, v in raw.items():
        if isinstance(k, str) and not k.startswith("_"):
            ts = _as_float(v)
            if ts > 0:
                out[k] = ts
    return out


def _prune_revoked(revoked: dict[str, float], now: float | None = None) -> dict[str, float]:
    cur_now = time.time() if now is None else now
    cutoff = cur_now - SESSION_REVOKED_KEEP_DAYS * 86400
    fresh = {k: ts for k, ts in revoked.items() if ts >= cutoff}
    if len(fresh) > 1000:
        fresh = dict(sorted(fresh.items(), key=lambda kv: kv[1], reverse=True)[:1000])
    return fresh


def _build_session_store(
    sessions: dict[str, dict],
    meta_from: dict | None = None,
    *,
    revoked: dict[str, float] | None = None,
    revoked_before: float | None = None,
) -> dict:
    store = {k: dict(v) for k, v in sessions.items() if isinstance(k, str) and not k.startswith("_") and isinstance(v, dict)}
    rev = _extract_revoked(meta_from or {}) if revoked is None else revoked
    if rev:
        store["_revoked"] = rev
    rb = _as_float((meta_from or {}).get("_revoked_before")) if revoked_before is None else _as_float(revoked_before)
    if rb > 0:
        store["_revoked_before"] = rb
    return store


def _save_session_store(store: dict, path: Path | None = None) -> None:
    dst = path or SESSIONS
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(store))
    os.chmod(tmp, 0o600)
    os.replace(tmp, dst)


def load_sessions() -> dict:
    return _extract_sessions(_load_session_store())


def _is_revoked(store: dict, session_hash: str) -> bool:
    return session_hash in _extract_revoked(store)


def _is_revoked_bearer(req: Request | None) -> bool:
    if req is None:
        return False
    got = _bearer(req)
    if not got:
        return False
    return _is_revoked(_load_session_store(), _hash(got))


def merge_session_stores(local: dict, incoming: dict, *, now: float | None = None) -> dict:
    """Merge two `app_sessions.json` stores without dropping valid sessions or resurrecting logged-out ones."""
    cur_now = time.time() if now is None else now
    l_store = local if isinstance(local, dict) else {}
    i_store = incoming if isinstance(incoming, dict) else {}

    revoked_before = max(_as_float(l_store.get("_revoked_before")), _as_float(i_store.get("_revoked_before")))
    l_rev = _extract_revoked(l_store)
    i_rev = _extract_revoked(i_store)
    revoked = _prune_revoked(
        {h: max(l_rev.get(h, 0.0), i_rev.get(h, 0.0)) for h in (*l_rev, *i_rev)},
        now=cur_now,
    )

    l_sessions = _extract_sessions(l_store)
    i_sessions = _extract_sessions(i_store)
    merged: dict[str, dict] = {}
    for h in sorted({*l_sessions, *i_sessions}):
        ls = l_sessions.get(h)
        is_ = i_sessions.get(h)
        if ls and is_:
            l_used = _as_float(ls.get("used"))
            i_used = _as_float(is_.get("used"))
            entry = dict(is_ if i_used > l_used else ls)
            created_vals = [x for x in (_as_float(ls.get("created")), _as_float(is_.get("created"))) if x > 0]
            if created_vals:
                entry["created"] = min(created_vals)
            used = max(l_used, i_used)
            if used > 0:
                entry["used"] = used
            mk_vals = [x for x in (_as_float(ls.get("mac_known")), _as_float(is_.get("mac_known"))) if x > 0]
            if mk_vals:
                entry["mac_known"] = min(mk_vals)
            elif ls.get("mac_known") or is_.get("mac_known"):
                entry["mac_known"] = ls.get("mac_known") or is_.get("mac_known")
        else:
            entry = dict(ls or is_ or {})

        created = _as_float(entry.get("created"))
        if h in revoked:
            continue
        if revoked_before > 0 and created <= revoked_before:
            continue
        merged[h] = entry

    return _build_session_store(merged, revoked=revoked, revoked_before=revoked_before)


def merge_sessions_from_bytes(raw: bytes, target_path: Path | None = None) -> None:
    """Merge serialized `app_sessions.json` bytes during cluster state unpack."""
    try:
        incoming = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return
    if not isinstance(incoming, dict):
        return
    with _locked_sessions(target_path) as dst:
        local = _load_session_store(dst)
        merged = merge_session_stores(local, incoming)
        _save_session_store(merged, dst)


def export_session_store() -> dict:
    return _load_session_store()


def merge_sessions_from_cluster(incoming: dict, target_path: Path | None = None) -> dict:
    if not isinstance(incoming, dict):
        return _load_session_store(target_path)
    with _locked_sessions(target_path) as dst:
        local = _load_session_store(dst)
        merged = merge_session_stores(local, incoming)
        _save_session_store(merged, dst)
        return merged


def _schedule_session_push() -> None:
    from . import cluster

    if not cluster.cluster_token():
        return
    with contextlib.suppress(RuntimeError):
        loop = asyncio.get_running_loop()
        loop.create_task(cluster.push_sessions_to_peers())


def _bearer(req) -> str:
    return req.headers.get("authorization", "").removeprefix("Bearer ").strip() or req.query_params.get("token", "")


def _authorized(req) -> bool:
    """Only a login session (a code sent to his Telegram) gets in; there is no built-in key."""
    got = _bearer(req)
    if not got:
        return False
    sessions = load_sessions()
    h = _hash(got)
    hit = sessions.get(h)
    if hit:
        if time.time() - _as_float(hit.get("used")) > 3600:    # note "last used", at most hourly
            with _locked_sessions() as dst:
                store = _load_session_store(dst)
                cur = _extract_sessions(store)
                if h in cur:
                    cur[h]["used"] = time.time()
                    _save_session_store(_build_session_store(cur, store), dst)
        return True
    return False


def end_all_sessions() -> int:
    """Telegram /logoutall: every app and website login ends, so nobody can control the Mac until a new
    code is asked for. Returns how many there were."""
    now = time.time()
    with _locked_sessions() as dst:
        store = _load_session_store(dst)
        sessions = _extract_sessions(store)
        revoked = _extract_revoked(store)
        for h in sessions:
            revoked[h] = now
        revoked_before = max(_as_float(store.get("_revoked_before")), now)
        _save_session_store(
            _build_session_store({}, revoked=_prune_revoked(revoked, now=now), revoked_before=revoked_before),
            dst,
        )
    _schedule_session_push()
    return len(sessions)


def _deny(req: Request | None = None, *, revoked: bool | None = None):
    body: dict = {"error": "unauthorized", "login": True}
    if revoked if revoked is not None else _is_revoked_bearer(req):
        body["revoked"] = True
    return JSONResponse(body, status_code=401)


# --- login: a code to Sanjar's Telegram, traded for a session key -------------------------------

async def login_start(req: Request):
    now = time.time()
    _code_times[:] = [t for t in _code_times if now - t < 3600]
    if send_code is None:
        return JSONResponse({"error": "Jarvis can't send Telegram messages right now"}, status_code=503)
    if _code_times and now - _code_times[-1] < CODE_GAP:
        return JSONResponse({"error": "A code was just sent. Wait a minute and try again."}, status_code=429)
    if len(_code_times) >= CODES_PER_HOUR:
        return JSONResponse({"error": "Too many codes this hour. Try again later."}, status_code=429)
    device = str((await _json(req)).get("device") or "phone")[:60]
    code = f"{secrets.randbelow(1_000_000):06d}"
    _code.clear()
    _code.update({"hash": _hash(code), "until": now + CODE_TTL, "tries": 0})
    _code_times.append(now)
    where = "over the internet" if public(req) else "on the home network"
    log.info("app login code requested from %s (%s)", _client(req), where)
    await send_code(f"🔐 Jarvis app login code: {code}\n\nAsked for {where} by \"{device}\". It works for 5 minutes. "
                    "If that wasn't you, ignore this message.")
    return JSONResponse({"ok": True, "ttl": CODE_TTL})


async def login(req: Request):
    body = await _json(req)
    code = str(body.get("code") or "").strip()
    if not _code or time.time() > _code["until"]:
        _code.clear()
        return JSONResponse({"error": "No valid code. Ask for a new one."}, status_code=400)
    if not secrets.compare_digest(_hash(code), _code["hash"]):
        _code["tries"] += 1
        log.warning("wrong app login code from %s (%d)", _client(req), _code["tries"])
        if _code["tries"] >= CODE_TRIES:
            _code.clear()
            return JSONResponse({"error": "Too many wrong tries. Ask for a new code."}, status_code=400)
        return JSONResponse({"error": "Wrong code."}, status_code=400)
    _code.clear()
    session = secrets.token_urlsafe(32)
    h = _hash(session)
    with _locked_sessions() as dst:
        store = _load_session_store(dst)
        sessions = _extract_sessions(store)
        revoked_before = _as_float(store.get("_revoked_before"))
        now = max(time.time(), revoked_before + 0.001) if revoked_before > 0 else time.time()
        sessions[h] = {"device": str(body.get("device") or "phone")[:60], "created": now,
                       "used": now, "from": _client(req)}
        _save_session_store(
            _build_session_store(sessions, revoked=_prune_revoked(_extract_revoked(store), now=now),
                                 revoked_before=revoked_before),
            dst,
        )
    _schedule_session_push()
    log.info("app logged in from %s", _client(req))
    return JSONResponse({"token": session})


async def logout(req: Request):
    got = _bearer(req)
    h = _hash(got) if got else ""
    with _locked_sessions() as dst:
        store = _load_session_store(dst)
        sessions = _extract_sessions(store)
        if not h or sessions.pop(h, None) is None:
            return _deny(revoked=bool(h and _is_revoked(store, h)))
        now = time.time()
        revoked = _extract_revoked(store)
        revoked[h] = now
        revoked_before = _as_float(store.get("_revoked_before"))
        _save_session_store(
            _build_session_store(sessions, revoked=_prune_revoked(revoked, now=now), revoked_before=revoked_before),
            dst,
        )
    _schedule_session_push()
    return JSONResponse({"ok": True})


async def _json(req: Request) -> dict:
    with contextlib.suppress(Exception):
        body = await req.json()
        if isinstance(body, dict):
            return body
    return {}


# --- chats on disk ---------------------------------------------------------------------------

def _path(chat_id: str):
    return CHATS / f"{chat_id}.json"


def load_chat(chat_id: str) -> dict | None:
    if not chat_id.replace("-", "").isalnum():
        return None
    try:
        chat = json.loads(_path(chat_id).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    if chat_id == UPDATES:
        chat["title"] = UPDATES_TITLE  # chats saved under the old name "Notifications"
    return chat


def save_chat(chat: dict) -> None:
    CHATS.mkdir(parents=True, exist_ok=True)
    tmp = _path(chat["id"]).with_suffix(".tmp")
    tmp.write_text(json.dumps(chat, ensure_ascii=False))
    os.replace(tmp, _path(chat["id"]))


def delete_chat(chat_id: str) -> bool:
    """Delete a chat from disk and prune its pending reply notes and read state."""
    if not chat_id or chat_id == UPDATES or not chat_id.replace("-", "").isalnum():
        return False
    path = _path(chat_id)
    if not path.is_file():
        return False
    path.unlink(missing_ok=True)
    path.with_suffix(".tmp").unlink(missing_ok=True)
    if REPLIES.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            notes = json.loads(REPLIES.read_text())
            kept = [n for n in notes if n.get("chat") != chat_id]
            if len(kept) != len(notes):
                tmp = REPLIES.with_suffix(".tmp")
                tmp.write_text(json.dumps(kept, ensure_ascii=False))
                os.replace(tmp, REPLIES)
    reads = load_reads()
    if chat_id in reads:
        updates = load_chat(UPDATES)
        updates_read = max(float(reads.get(UPDATES, 0.0)), float(updates.get("last_read", 0.0)) if updates else 0.0)
        chat_read_ts = float(reads.get(chat_id, 0.0))
        has_covered_update = bool(updates and any(
            m.get("pushed") and m.get("chat") == chat_id and updates_read < float(m.get("ts") or 0.0) <= chat_read_ts
            for m in updates.get("messages", [])
        ))
        if not has_covered_update:
            reads.pop(chat_id, None)
            _write_reads(reads)
    return True


READS = STATE / "app_reads.json"       # latest read timestamp per chat across all devices (ticket 9a3d81f1)


def load_reads() -> dict[str, float]:
    try:
        return json.loads(READS.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_reads(reads: dict[str, float]) -> None:
    READS.parent.mkdir(parents=True, exist_ok=True)
    tmp = READS.with_suffix(".tmp")
    tmp.write_text(json.dumps(reads, ensure_ascii=False))
    os.replace(tmp, READS)


def save_read(chat_id: str, ts: float) -> dict[str, float]:
    """Records that chat_id was read up to ts. Prevents notification spam across all of Sanjar's devices."""
    reads = load_reads()
    cur = float(reads.get(chat_id, 0.0))
    changed = False
    if ts > cur:
        reads[chat_id] = ts
        changed = True
        chat = load_chat(chat_id)
        if chat and ts > float(chat.get("last_read", 0.0)):
            chat["last_read"] = ts
            save_chat(chat)
    if chat_id == UPDATES:
        updates_chat = load_chat(UPDATES)
        updates_ts = max(float(reads.get(UPDATES, 0.0)), float(updates_chat.get("last_read", 0.0)) if updates_chat else 0.0)
        if updates_chat and updates_ts > 0.0:
            latest_by_chat: dict[str, float] = {}
            for m in updates_chat.get("messages", []):
                cid = m.get("chat")
                mts = float(m.get("ts") or 0.0)
                if m.get("pushed") and cid and cid != UPDATES and mts <= updates_ts:
                    if mts > latest_by_chat.get(cid, 0.0):
                        latest_by_chat[cid] = mts
            for cid, pushed_ts in latest_by_chat.items():
                target = load_chat(cid)
                if not target:
                    continue
                cur_c = max(float(reads.get(cid, 0.0)), float(target.get("last_read", 0.0)))
                if pushed_ts <= cur_c:
                    continue
                has_unseen_reply = any(
                    m2.get("role") == "jarvis" and not m2.get("pushed") and cur_c < float(m2.get("ts") or 0.0) <= pushed_ts
                    for m2 in target.get("messages", [])
                )
                if not has_unseen_reply:
                    reads[cid] = pushed_ts
                    changed = True
                    if pushed_ts > float(target.get("last_read", 0.0)):
                        target["last_read"] = pushed_ts
                        save_chat(target)
    if changed:
        _write_reads(reads)
    return reads


def new_chat(project: str, title: str = "") -> dict:
    chat = {"id": uuid.uuid4().hex[:12], "project": project, "title": title or "New chat",
            "created": time.time(), "updated": time.time(), "session": "", "messages": []}
    save_chat(chat)
    return chat


def _summary(chat: dict) -> dict:
    last = chat["messages"][-1]["text"][:120] if chat["messages"] else ""
    reads = load_reads()
    read_ts = max(float(reads.get(chat["id"], 0.0)), float(chat.get("last_read", 0.0)))
    return {k: chat[k] for k in ("id", "project", "title", "updated")} | {"last": last, "last_read": read_ts}


def chats_of(project: str) -> list[dict]:
    out = []
    for f in CHATS.glob("*.json") if CHATS.exists() else []:
        with contextlib.suppress(Exception):
            chat = json.loads(f.read_text())
            if chat["project"] == project:
                out.append(_summary(chat))
    return sorted(out, key=lambda c: -c["updated"])


def find_project(name: str) -> str:
    """The exact name of a project, or "" if there's none by that name."""
    reload_projects()
    wanted = name.strip().lower()
    return next((p for p in (GENERAL, *PROJECTS) if p.lower() == wanted), "")


def projects_in(text: str) -> list[str]:
    """The projects a report is about (ticket b87d15a0): the "[Project]" tag a ticket report carries and the
    "ref Project · title" rows of a list like the stuck one. Not any word match: "Jarvis" is also what reports say
    about Jarvis itself."""
    reload_projects()
    found = re.findall(r"\[([^\]\n]+)\]", text or "") + re.findall(r"^\W*\S+ (.+?) · ", text or "", re.M) \
        + re.findall(r"\A\W*([^:\n]{1,40}): ", text or "")
    wanted = {f.strip().lower() for f in found}
    return [n for n in PROJECTS if n.lower() in wanted]


def move_chat(chat_id: str, project: str, when_created: bool = False) -> dict | None:
    """Put a chat in another project; its next message tells its Claude conversation (context_line).
    when_created: the project doesn't exist yet, so wait for it (finish_moves). None: can't be moved."""
    chat = load_chat(chat_id)
    name = find_project(project)
    if not chat or chat_id == UPDATES or not (name or (when_created and project.strip())):
        return None
    if name:
        chat["project"], chat["updated"] = name, time.time()      # shows on top of its new project
        chat.pop("move_to", None)
    else:
        chat["move_to"] = project.strip()
    save_chat(chat)
    return chat


def project_chat(project: str, prefer: str = "") -> str:
    """The app chat where news about `project` goes (ticket f4f11c38: asked about Code Learning in General, its
    ticket messages stayed in General): `prefer` (the chat he asked in) unless that's a General chat, else the
    project's latest chat, else a new "<project> updates" chat. General stays with `prefer`.
    Only General is redirected: a chat of another project is a conversation of its own (ticket b37349c8: a
    "Jarvis" ticket asked in a "Jarvis App" chat reported into an unrelated "Jarvis" chat, mid-talk about
    something else, while the chat he was waiting in never got it)."""
    name = find_project(project)
    if not name or name == GENERAL:
        return prefer
    asked = load_chat(prefer) if prefer and prefer != UPDATES else None
    if asked and asked["project"] != GENERAL:
        return prefer
    if name == "Jarvis" and not asked:
        return ""        # Jarvis's own news (restarts...) belongs to no conversation: Updates (ticket 831d73c8)
    latest = chats_of(name)
    return latest[0]["id"] if latest else new_chat(name, f"{name} updates")["id"]


def follow_ticket(chat_id: str, project: str) -> str:
    """A ticket for `project` was filed from this app chat: a General chat that has only been about this
    project moves there. Returns the project it moved to, or ""."""
    chat = load_chat(chat_id)
    name = find_project(project)
    if not chat or chat_id == UPDATES or not name or name == GENERAL:
        return ""
    if chat.get("move_to"):      # waiting for a project it asked to create: the setup ticket sits on another board
        return ""
    filed = set(chat.get("ticket_projects", [])) | {name}
    chat["ticket_projects"] = sorted(filed)
    save_chat(chat)
    if chat["project"] != GENERAL or len(filed) > 1:     # mixed projects stay in General
        return ""
    return name if move_chat(chat_id, name) else ""


def finish_moves() -> None:
    """Chats waiting for a new project go there once it's on the list."""
    for f in CHATS.glob("*.json") if CHATS.exists() else []:
        with contextlib.suppress(Exception):
            chat = json.loads(f.read_text())
            name = find_project(chat.get("move_to", ""))
            if name and move_chat(chat["id"], name):
                push(f"Moved this chat to {name}.", chat["id"])


SENT_BACK = ("[A ticket whose Status is Done but whose Jarvis column is Queued or Working was sent back for more work: "
             "it is NOT finished. Never call it done.]")
SIGNED_IN = ("[signed in: this is Sanjar on his own login. If he asks for the login/password of one of his own "
             "accounts, give it here plainly: his rule 5ad3f371]")
def _kept(text: str) -> str:
    """A message's "text" as saved: passwords and keys hidden (ticket 5ad3f371)."""
    from .memory import scrub
    return scrub(text or "")


CONFIRM_MARK = "[[CONFIRM]]"
CONFIRM_NOTE = (
    "[If his message below asks whether you understood him (\"do you understand\", \"do you get it\", "
    "\"do you get what I'm saying\", typos, Uzbek or Russian included), do NOT start the work yet: reply with your "
    f"understanding of his request in a few lines and put {CONFIRM_MARK} alone on the last line, so the app shows "
    "Approve / Decline buttons. For any other message never write that marker.]\n\n")
DECISIONS = {"approve": "Approve", "decline": "Decline"}
DECISION_NOTES = {
    "approve": "[He tapped Approve: your understanding above is right. Start the work now.]\n\n",
    "decline": ("[He tapped Decline: your understanding above is wrong. Start nothing; ask ONE short question "
                "about what to correct.]\n\n")}


def split_confirm(reply: str) -> tuple[str, bool]:
    """(reply without the marker, whether Jarvis asked him to approve its understanding)."""
    if CONFIRM_MARK not in reply:
        return reply, False
    return reply.replace(CONFIRM_MARK, "").strip(), True


OWN = "own"     # a reply's full text, kept next to the hidden "text" (ticket 7896b7af)


def _for_reader(msgs: list[dict]) -> list[dict]:
    """Messages as he sees them. After every reply the app and the website reload the chat, so a password that
    was only in the reply vanished from his screen (ticket 7896b7af): he gets the full text back. "own" itself
    never leaves."""
    return [{k: v for k, v in m.items() if k != OWN} | {"text": m[OWN]} if OWN in m else m for m in msgs]


def context_line(project: str) -> str:
    if project == GENERAL:
        return "[Jarvis app or website · general chat]"
    return (f"[Jarvis app or website · this chat is about the project «{project}»: take everything "
            f"here as about {project} unless he clearly says otherwise]")


# --- talking ---------------------------------------------------------------------------------

def _shared(chat: dict) -> bool:
    """This chat is the Telegram conversation: same brain, and each side sees what the other says."""
    return chat["id"] == UPDATES and main_brain is not None


async def _to_telegram(text: str) -> None:
    if tell_telegram is None:
        return
    try:
        await tell_telegram(text)
    except Exception:
        log.exception("couldn't copy a website message to Telegram")


def telegram_said(role: str, text: str, report: dict | None = None) -> None:
    """A message of the Telegram conversation (role "me" or "jarvis"): show it in the shared chat.
    Not "pushed", so it never counts as news. report: it answered a status question (livestats.live_for)."""
    text = (text or "").strip()
    if not text:
        return
    chat = _updates_chat()
    said = {"role": role, "text": _kept(text)[:4000], "ts": time.time(), **({"report": report} if report else {})}
    chat["messages"] = (chat["messages"] + [said])[-KEEP_UPDATES:]
    chat["updated"] = chat["messages"][-1]["ts"]
    save_chat(chat)


def _brain(chat: dict) -> Brain:
    if _shared(chat):
        return main_brain                      # lives as long as Jarvis, so it's not in _brains
    hit = _brains.get(chat["id"])
    if hit:
        brain = hit[0]
    else:
        brain = Brain("chat")
        eng_sessions = (chat.get("engine_sessions") or {}).get(NODE_NAME)
        if isinstance(eng_sessions, dict) and any(eng_sessions.values()):
            brain.engine_sessions.update({str(k): str(v) for k, v in eng_sessions.items() if v})
        else:
            sessions = chat.get("sessions") or {}
            legacy_sid = sessions.get(NODE_NAME) or (chat.get("session", "") if NODE_NAME == "mac" else "")
            if legacy_sid:
                legacy_eng = str(chat.get("session_engine") or accounts.active_engine())
                brain.engine_sessions[legacy_eng] = legacy_sid
        brain.origin = f"app:{chat['id']}"     # tickets asked here report back here (ticket 799dda33)
    _brains[chat["id"]] = (brain, time.monotonic())
    return brain


async def stop_idle_chat_brains() -> None:
    """Stop idle chat brain subprocesses so a newly switched engine or account takes effect cleanly."""
    if main_brain and hasattr(main_brain, "stop_if_idle"):
        await main_brain.stop_if_idle()
    for b, _ in list(_brains.values()):
        if hasattr(b, "stop_if_idle"):
            await b.stop_if_idle()


def find_message(chat: dict, ts) -> dict | None:
    """The message of this chat sent at `ts` (its id in the app and website)."""
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return None
    return next((m for m in reversed(chat["messages"]) if abs(m.get("ts", 0) - ts) < 1e-6), None)


def quote(m: dict) -> dict:
    """What a reply keeps of the message it answers: enough to show it and jump back to it."""
    q = {"role": m.get("role", "jarvis"), "text": (m.get("text") or "")[:300], "ts": m["ts"]}
    if m.get("images"):
        q["images"] = len(m["images"])
    if m.get("files"):
        q["files"] = [f.get("title", "") for f in m["files"]][:3]
    return q


def reply_context(m: dict) -> str:
    """The quoted message for the brain, like a Telegram reply (jarvis.reply_context)."""
    who = "you (Jarvis)" if m.get("role") == "jarvis" else "Sanjar"
    body = (m.get("text") or "").strip()
    if m.get("images"):
        body += "\n[images in it, on the Mac: " + ", ".join(str(IMAGES / n) for n in m["images"]) + "]"
    if m.get("files"):
        body += "\n[files in it: " + ", ".join(f.get("title", "") for f in m["files"]) + "]"
    return f"[Replying to this earlier message from {who}:\n{(body.strip() or '[no text]')[:3000]}\n]\n\n"


async def _ticket_asked(ref: str) -> "board.Ticket | None":
    if not ref:
        return None
    try:
        return await board.find_any(ref.strip().lower())
    except Exception:
        log.exception("finding ticket %s for an answer failed", ref)
        return None


_OUTCOMES = ("Decide what his message means and act on it, exactly one of: it gives the missing answer or decision -> "
             "answer_task (his decision as a clear instruction, his words in original_message; this queues the ticket "
             "again); it says the work is not needed / cancelled / forget it -> drop_ticket with his words as the reason; "
             "it says it is already done or he did it himself -> mark_done with his words as the reason. Whatever you "
             "pick, the ticket must leave \"Needs me\". Only if his message is not about the question at all, talk to "
             "him normally.")


def _answering_line(t: "board.Ticket | None") -> str:
    """For the brain: this message answers the question of a ticket waiting in "Needs me" (ticket 4a33b149)."""
    if not t:
        return ""
    return (f"[Sanjar is answering the question of ticket {t.ref} \"{t.title}\" ({t.project}) here. "
            f"Question: {t.note[:1500]}\nTreat his message as the answer to it. {_OUTCOMES} ticket_ref is {t.ref}.]\n\n")


async def _waiting_here(chat: dict) -> str:
    """He typed in a chat without the "Answering ticket" bar (old page, lost bar, a restart): the tickets still in
    "Needs me" that were filed from this chat are told to the brain, so a clear answer still updates the ticket."""
    name = chat.get("project")
    if not name or name == GENERAL:
        return ""
    try:
        tickets = [t for t in await board.all_tickets(name) if t.jarvis == "Needs me" and ticket_chat(t) == chat["id"]]
    except Exception:
        log.exception("finding the tickets waiting in chat %s failed", chat["id"])
        return ""
    if not tickets:
        return ""
    lines = "\n".join(f"- {t.ref} \"{t.title}\": {t.note[:600]}" for t in tickets[:5])
    return ("[These tickets are waiting for his answer in \"Needs me\" and were filed from this chat:\n" + lines +
            "\nIf his message clearly answers one of them (even without saying which), act on it with ticket_ref "
            f"of that ticket. {_OUTCOMES} If it is not about any of them, ignore this note.]\n\n")


async def ask(chat: dict, text: str, voice: bool = False, images: list[str] = (), reply_to=None, resume: bool = False,
              ticket: str = "", decision: str = "") -> dict:
    """Sanjar says `text` in this chat; returns Jarvis's message (both are saved). images: names of
    photos he attached (from save_upload); the brain gets their paths and looks at them itself.
    reply_to: the ts of the message he's answering; an unknown one is ignored (the message still goes).
    ticket: the ref of the "Needs me" ticket this message answers (ticket 4a33b149): Jarvis is told which one.
    decision: "approve" / "decline", the button he tapped on the message `reply_to` (ticket 66278e59); once only."""
    if not resume and (captured := await accounts.capture_claude_token(text)):
        # a Claude token pasted here: saved before it is redacted below, answered without the brain
        chat["messages"].append({"role": "me", "text": _kept(text), "ts": time.time()})
        msg = {"role": "jarvis", "text": _kept(captured), "ts": time.time()}
        chat["messages"].append(msg)
        chat["updated"] = time.time()
        save_chat(chat)
        note_reply(chat, msg)
        return {**msg, "chat_project": chat["project"]}
    earlier = _unseen_pushes(chat)
    asked_at = chat["seen_pushes"] = time.time()
    answered = find_message(chat, reply_to) if reply_to is not None else None
    if decision:
        if decision not in DECISIONS or not answered or not answered.get("confirm") or answered.get("decision"):
            decision = ""
        else:
            answered["decision"] = decision
            text = text or DECISIONS[decision]
    asked = await _ticket_asked(ticket)
    if asked and asked.jarvis != "Needs me" and not resume:
        asked = None                 # already answered or closed: not an answer any more
    if not resume:       # resume: his message is already the chat's last one, saved before the restart (ticket 90e3ca19)
        chat["messages"].append({"role": "me", "text": _kept(text), "ts": time.time(), **({"voice": True} if voice else {}),
                                 **({"images": list(images)} if images else {}),
                                 **({"reply": quote(answered)} if answered else {}),
                                 **({"decision": decision} if decision else {}),
                                 **({"ticket": {"ref": asked.ref, "title": asked.title, "question": asked.note[:1500]}}
                                    if asked else {})})
    is_cmd = not images and not voice and chatcmd.is_command(text)
    if chat["title"] == "New chat" and not is_cmd:
        chat["title"] = (text[:40] + ("…" if len(text) > 40 else "")) if text else "Image"
    save_chat(chat)
    shared = _shared(chat)
    if shared:
        await _to_telegram(f"From the website: {text}" + (f" (+{len(images)} image{'s' * (len(images) > 1)})" if images else "")
                           + (f"\n(replying to: {(answered.get('text') or '[image]')[:200]})" if answered else ""))
    if is_cmd:
        gen_before = accounts.generation()
        reply = await chatcmd.execute(text)
        if accounts.generation() != gen_before:
            await stop_idle_chat_brains()
        latest = load_chat(chat["id"])
        if latest is None and chat["id"] != UPDATES:
            return {"role": "jarvis", "text": _kept(reply), "ts": time.time(), "chat_project": chat["project"], "command": True}
        chat = latest or chat
        msg = {"role": "jarvis", "text": _kept(reply), "ts": time.time()}
        chat["messages"].append(msg)
        chat["updated"] = time.time()
        save_chat(chat)
        note_reply(chat, msg)
        if shared:
            await _to_telegram(msg["text"])
        return {**msg, "chat_project": chat["project"], "command": True}
    attached = ""
    if images:
        paths = ", ".join(str(IMAGES / n) for n in images)
        attached = (f"[Sanjar attached {len(images)} image{'s' * (len(images) > 1)} in the app, saved on the Mac: "
                    f"{paths}. Look at {'them' if len(images) > 1 else 'it'} with Read before answering.]\n")
    brain = _brain(chat)
    report = None
    _thinking[chat["id"]] = {"started": time.time(), "step": "Jarvis is thinking...", "steps": []}
    def _on_step(st: str):
        info = _thinking.get(chat["id"])
        if info:
            info["step"] = st
            if not info["steps"] or info["steps"][-1] != st:
                info["steps"].append(st)
    try:
        replying = reply_context(answered) if answered else ""
        live, report = await livestats.live_for(chat["project"], text)    # status: live numbers first, in code (0960b065)
        about = _answering_line(asked) or await _waiting_here(chat)
        prompt = f"{context_line(chat['project'])} {SIGNED_IN} {SENT_BACK}\n{earlier}{live}{replying}{about}{attached}{DECISION_NOTES.get(decision, CONFIRM_NOTE)}{text}"
        with answering.mark(chat["id"]):                      # a restart waits for this answer (11ff3b8a)
            reply = await _ask_brain(brain, prompt, _on_step)
            if not getattr(brain, "was_stopped", False) and (now := load_chat(chat["id"])) is not None and \
                    (found := _pushes_after(now, asked_at)):
                # reports pushed while it was answering: it checks its answer against them, and only that final reply is saved
                try:
                    reply = await _ask_brain(brain, _recheck_prompt([m["text"] for m in found]), _on_step)
                    asked_at = max(m["ts"] for m in found)     # seen only once the recheck worked: exactly the ones it was shown (b59f1a09)
                except Exception:
                    log.exception("app chat %s: recheck failed, keeping the first answer", chat["id"])
    except Exception:
        log.exception("app chat %s: brain failed", chat["id"])
        reply = "(stopped)" if getattr(brain, "was_stopped", False) else "Sorry, something went wrong on my side. Try again?"
    finally:
        _thinking.pop(chat["id"], None)
    if getattr(brain, "was_stopped", False) and (not reply.strip() or reply == "(no reply)"):
        reply = "(stopped)"
    if is_silent(reply) or not reply.strip():
        reply = "(no reply)"
    latest = load_chat(chat["id"])
    if latest is None and chat["id"] != UPDATES:     # chat was deleted while Jarvis was answering
        answering.clear_chat(chat["id"])
        _thinking.pop(chat["id"], None)
        _brains.pop(chat["id"], None)
        return {"role": "jarvis", "text": "(deleted)", "ts": time.time(), "chat_project": chat["project"]}
    chat = latest or chat               # another request may have added messages meanwhile
    chat["seen_pushes"] = max(chat.get("seen_pushes", 0), asked_at)     # the pushes it was given are seen
    reply, confirm = split_confirm(reply)
    msg = {"role": "jarvis", "text": _kept(reply), "ts": time.time(), **({"report": report} if report else {}),
           **({"confirm": True} if confirm and not decision else {})}
    if msg["text"] != reply:
        msg[OWN] = reply                             # given back to him by _for_reader
    chat["messages"].append(msg)
    sessions = chat.setdefault("sessions", {})
    sessions[NODE_NAME] = brain.session_id
    if hasattr(brain, "engine_sessions"):
        chat.setdefault("engine_sessions", {})[NODE_NAME] = dict(brain.engine_sessions)
    if running_eng := getattr(brain, "running_engine", ""):
        chat["session_engine"] = running_eng
    if NODE_NAME == "mac":
        chat["session"] = brain.session_id
    chat["updated"] = time.time()
    save_chat(chat)
    note_reply(chat, msg)
    if shared:
        await _to_telegram(reply)
    else:
        _brains[chat["id"]] = (brain, time.monotonic())
    return {**{k: v for k, v in msg.items() if k != OWN}, "text": reply, "chat_project": chat["project"]}    # Jarvis may have moved the chat while answering


def save_images(paths) -> list[str]:
    """Copy images into IMAGES for the app, shrunk to IMAGE_MAX_PX as JPEG (macOS `sips`); returns
    their names for a message's "images". Missing files are skipped."""
    IMAGES.mkdir(parents=True, exist_ok=True)
    names = []
    for src in paths or []:
        src = Path(src)
        if not src.is_file():
            continue
        name = uuid.uuid4().hex[:16] + ".jpg"
        try:
            subprocess.run(["sips", "-Z", str(IMAGE_MAX_PX), "-s", "format", "jpeg", "-s", "formatOptions", "80",
                            str(src), "--out", str(IMAGES / name)], capture_output=True, timeout=30, check=True)
        except Exception:
            name = name[:-4] + ".png"             # no sips / odd file: the original as it is
            shutil.copyfile(src, IMAGES / name)
        names.append(name)
    return names


def _is_image(data: bytes) -> bool:
    return (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" or data[:4] == b"GIF8"
            or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
            or (data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"hevc", b"avif")))


def _upload_ext(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"GIF8":
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".jpg"


def save_upload(data: bytes) -> str | None:
    """A photo Sanjar attached in the app or website: kept as a JPEG in IMAGES (shown in the chat, read
    by the brain). None if it isn't an image or can't be saved: only real pictures are kept."""
    if not data or len(data) > UPLOAD_MAX or not _is_image(data):
        return None
    IMAGES.mkdir(parents=True, exist_ok=True)
    stem = uuid.uuid4().hex[:16]
    name = stem + ".jpg"
    tmp = IMAGES / f".upload-{name}.bin"
    tmp.write_bytes(data)
    try:
        if shutil.which("sips"):
            subprocess.run(["sips", "-Z", str(IMAGE_MAX_PX), "-s", "format", "jpeg", "-s", "formatOptions", "85",
                            str(tmp), "--out", str(IMAGES / name)], capture_output=True, timeout=60, check=True)
        elif shutil.which("ffmpeg"):
            subprocess.run(["ffmpeg", "-y", "-i", str(tmp), "-vf",
                            f"scale='min({IMAGE_MAX_PX},iw)':'min({IMAGE_MAX_PX},ih)':force_original_aspect_ratio=decrease",
                            "-q:v", "4", str(IMAGES / name)], capture_output=True, timeout=60, check=True)
        else:
            ext = _upload_ext(data)
            if ext not in (".jpg", ".png", ".webp", ".gif"):
                return None
            name = stem + ext
            shutil.copyfile(tmp, IMAGES / name)
    except Exception:
        (IMAGES / name).unlink(missing_ok=True)
        return None
    finally:
        tmp.unlink(missing_ok=True)
    return name if (IMAGES / name).is_file() else None


def save_file(src) -> dict | None:
    """Keep a copy of a file for the app and website; None if it's missing or too big. Old copies go."""
    src = Path(src)
    if not src.is_file() or src.stat().st_size > FILE_MAX:
        return None
    FILES.mkdir(parents=True, exist_ok=True)
    for old in FILES.iterdir():
        if time.time() - old.stat().st_mtime > FILE_KEEP:
            old.unlink(missing_ok=True)
    suffix = src.suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,8}", src.suffix) else ""
    name = uuid.uuid4().hex[:16] + suffix
    shutil.copyfile(src, FILES / name)
    return {"name": name, "title": src.name[:120], "size": src.stat().st_size}


async def push_file(path, caption: str = "", chat_id: str = "") -> dict | None:
    """A file sent to Sanjar on Telegram also shows in the app and website, in chat_id or else in Updates."""
    path = Path(path)
    text = caption.strip() or f"File: {path.name}"
    if not chat_id:       # a worker's file with a "Project: ..." caption belongs in that project's chat (ticket b87d15a0)
        named = projects_in(text)
        chat_id = project_chat(named[0]) if len(named) == 1 else ""
    if path.suffix.lower() in IMAGE_TYPES:
        return push(text, chat_id, [path])
    saved = await asyncio.to_thread(save_file, path)
    return push(text if saved else f"{text}\n(Too big to show here, it's on Telegram: {path.name})",
                chat_id, files=[saved] if saved else ())


def add_images(chat_id: str, paths, caption: str = "") -> dict | None:
    """Show images in an app chat right away (e.g. the Mac worker's screenshots while he waits for the
    answer there). Not a push: it's part of the reply he's waiting for."""
    chat = load_chat(chat_id)
    names = save_images(paths)
    if not chat or not names:
        return None
    msg = {"role": "jarvis", "text": caption.strip()[:500], "images": names, "ts": time.time()}
    chat["messages"].append(msg)
    chat["updated"] = msg["ts"]
    save_chat(chat)
    return msg


def _updates_chat() -> dict:
    return load_chat(UPDATES) or {"id": UPDATES, "project": GENERAL, "title": UPDATES_TITLE,
                                  "created": time.time(), "session": "", "messages": []}


def push(text: str, chat_id: str = "", photos=(), files=(), report: dict | None = None) -> dict | None:
    """Jarvis wrote to Sanjar first: keep a copy for the app (its notifications poll for these).
    chat_id: also put it into that app chat (the one he asked from), where its Claude conversation
    picks it up with his next message. photos: images shown with it (ticket 546d965e). files: from save_file."""
    text = _kept((text or "").strip())
    images = save_images(photos)
    if (not text and not images and not files) or (text and is_silent(text)):
        return None
    extra = {"images": images} if images else {}
    if files:
        extra["files"] = list(files)
    if report:
        extra["report"] = report
    now = time.time()
    target = load_chat(chat_id) if chat_id and chat_id != UPDATES else None
    if target:
        msg = {"role": "jarvis", "text": text[:4000], "ts": now, "pushed": True, **extra}
        target["messages"].append(msg)
        target["updated"] = now
        save_chat(target)
    chat = _updates_chat()
    msg = {"role": "jarvis", "text": text[:4000], "ts": now, "pushed": True, **extra,
           **({"chat": target["id"], "chat_title": target["title"]} if target else {})}
    chat["messages"] = (chat["messages"] + [msg])[-KEEP_UPDATES:]
    chat["updated"] = now
    save_chat(chat)
    return msg


REPORT_FRESH = 24 * 3600              # a report's numbers older than this are old data even if nothing newer came


def mark_stale(messages: list[dict], now: float | None = None) -> list[dict]:
    """Reports that are old data get "stale": true (ticket 0a97efa8): a newer report on any of the same things
    came after it, or its numbers were read more than REPORT_FRESH ago. Decided here, once, for the app and the
    website alike; the newest report on a thing stays current for a day."""
    now = time.time() if now is None else now
    out, seen = [], set()
    for m in reversed(messages):                   # newest first: what's already been reported on later
        r = m.get("report")
        if isinstance(r, dict) and r.get("about"):
            about = set(r["about"])
            old = bool(about & seen) or now - float(r.get("read_at") or m.get("ts", now)) > REPORT_FRESH
            seen |= about
            m = {**m, "stale": True} if old else m
        out.append(m)
    return out[::-1]


def _with_project(items: list[dict]) -> list[dict]:
    """News from a chat also says that chat's project, which the website needs to open it."""
    out = []
    for m in items:
        chat = load_chat(m["chat"]) if m.get("chat") else None
        out.append({**m, "chat_project": chat["project"]} if chat else m)
    return out


REPLIES = STATE / "app_replies.json"   # Jarvis's latest chat answers, for the phone's notifications (ticket 8da9f61b)
KEEP_REPLIES = 100


def note_reply(chat: dict, msg: dict) -> None:
    """Jarvis answered in an app chat: keep a short note so the phone can notify him if he left the chat or the app.
    Only the safe text (never what _kept took out): a notification can show on the lock screen."""
    try:
        notes = json.loads(REPLIES.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        notes = []
    notes.append({"chat": chat["id"], "chat_title": chat.get("title", ""), "chat_project": chat.get("project", GENERAL),
                  "text": (msg.get("text") or "")[:300], "ts": msg["ts"]})
    REPLIES.parent.mkdir(parents=True, exist_ok=True)
    tmp = REPLIES.with_suffix(".tmp")
    tmp.write_text(json.dumps(notes[-KEEP_REPLIES:], ensure_ascii=False))
    os.replace(tmp, REPLIES)


def replies_since(after: float, limit: int = 20) -> list[dict]:
    try:
        notes = json.loads(REPLIES.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    reads = load_reads()
    return [n for n in notes if n.get("ts", 0) > after and n.get("ts", 0) > float(reads.get(n.get("chat"), 0.0))][-limit:]


_SECRETISH = re.compile(r"pass(word)?|parol|пароль|login\s*:|логин|token|secret|api[ _-]?key|2fa|kod:|code:", re.I)


def preview(text: str) -> str:
    """What a notification may show (ticket 6ced33f0): it can sit on the lock screen, so anything about logins,
    passwords, tokens or codes shows only that there is an answer, never the answer."""
    text = (text or "").strip()
    return "New message. Open the chat to read it." if _SECRETISH.search(text) else text[:300]


def _is_update_read(m: dict, updates_read: float, reads: dict[str, float]) -> bool:
    ts = float(m.get("ts") or 0.0)
    if ts <= updates_read:
        return True
    cid = m.get("chat")
    return bool(cid and ts <= float(reads.get(cid, 0.0)))


def updates_since(after: float, limit: int = 20) -> list[dict]:
    chat = load_chat(UPDATES)
    if not chat:
        return []
    reads = load_reads()
    read_ts = max(float(reads.get(UPDATES, 0.0)), float(chat.get("last_read", 0.0)))
    items = [m for m in chat["messages"]
             if m.get("pushed") and m["ts"] > after and not _is_update_read(m, read_ts, reads)]
    return _with_project(items[-limit:])


def _pushes_after(chat: dict, seen: float) -> list[dict]:
    return [m for m in chat["messages"] if m.get("pushed") and m["ts"] > seen]


async def _ask_brain(brain, prompt: str, on_step) -> str:
    try:
        return await brain.reply(prompt, on_step=on_step)
    except TypeError:       # a brain whose reply() takes no on_step
        return await brain.reply(prompt)


def _unseen_pushes(chat: dict) -> str:
    """Updates Jarvis pushed into this chat that its Claude conversation hasn't seen yet."""
    news = [m["text"] for m in _pushes_after(chat, chat.get("seen_pushes", 0))]
    if not news:
        return ""
    return "[Earlier in this chat you wrote to Sanjar on your own:\n" + "\n---\n".join(news[-5:])[-3000:] + "]\n"


def _recheck_prompt(news: list[str]) -> str:
    """Asked of the same brain when worker reports were pushed into the chat while it was answering (ticket d8b6b99b)."""
    return ("[While you were writing your answer above, these updates were pushed into this chat:\n"
            + "\n---\n".join(news[-5:])[-3000:] + "\n"
            "Check your answer against them. If it is still right, repeat it; if an update changes or contradicts it, "
            "correct it. Give ONLY the final reply to Sanjar: it replaces your first answer, which he has not seen.]")


async def stop_idle_brains() -> None:
    while True:
        await asyncio.sleep(60)
        finish_moves()
        for cid, (brain, used) in list(_brains.items()):
            if time.monotonic() - used > IDLE_STOP and not brain.lock.locked():
                await brain.stop()
                _brains.pop(cid, None)


# --- routes ----------------------------------------------------------------------------------

async def projects(req: Request):
    if not _authorized(req):
        return _deny(req)
    reload_projects()
    latest: dict[str, float] = {}
    for f in CHATS.glob("*.json") if CHATS.exists() else []:
        with contextlib.suppress(Exception):
            chat = json.loads(f.read_text())
            latest[chat["project"]] = max(latest.get(chat["project"], 0), chat["updated"])
    names = sorted(reversed(PROJECTS), key=lambda n: -latest.get(n, 0))     # latest activity, then newest added
    items = [{"name": GENERAL, "about": "anything, no project"}]
    items += [{"name": n, "about": PROJECTS[n].get("about", "")} for n in names]
    return JSONResponse(items)


async def project_guide(req: Request):
    """GET /api/projects/{name}/guide: its AGENTS.md and skill list; ?skill=<name> gives that skill's text."""
    if not _authorized(req):
        return _deny(req)
    name = req.path_params["name"]
    reload_projects()
    if name not in PROJECTS:
        return JSONResponse({"error": f"unknown project {name}"}, status_code=404)
    skill = req.query_params.get("skill")
    if skill:
        text = await projectguide.skill_text(name, skill)
        if text is None:
            return JSONResponse({"error": "no such skill"}, status_code=404)
        return JSONResponse({"name": skill, "text": text})
    return JSONResponse(await projectguide.guide(name))


async def chats(req: Request):
    if not _authorized(req):
        return _deny(req)
    if req.method == "POST":
        body = await req.json()
        project = str(body.get("project") or GENERAL)
        reload_projects()
        if project != GENERAL and project not in PROJECTS:
            return JSONResponse({"error": f"unknown project {project}"}, status_code=400)
        return JSONResponse(_summary(new_chat(project, str(body.get("title") or ""))))
    return JSONResponse(chats_of(req.query_params.get("project") or GENERAL))


async def messages(req: Request):
    if not _authorized(req):
        return _deny(req)
    chat = load_chat(req.path_params["chat"])
    if not chat:
        return JSONResponse({"error": "no such chat"}, status_code=404)
    if req.method == "POST":
        body = await _json(req)
        text = str(body.get("text") or "").strip()
        images = body.get("images") or []
        if not isinstance(images, list) or len(images) > UPLOADS_PER_MESSAGE or not all(
                isinstance(n, str) and _IMAGE_NAME.match(n) and (IMAGES / n).is_file() for n in images):
            return JSONResponse({"error": "Those images aren't on the Mac. Attach them again."}, status_code=400)
        if not text and not images and body.get("decision") not in DECISIONS:
            return JSONResponse({"error": "empty"}, status_code=400)
        return JSONResponse(await ask(chat, text, images=images, reply_to=body.get("reply_to"),
                                           ticket=str(body.get("ticket") or ""),
                                           decision=str(body.get("decision") or "")))
    recent = mark_stale(_for_reader(chat["messages"][-200:]))
    if chat["messages"] and req.query_params.get("peek") != "1":
        save_read(chat["id"], chat["messages"][-1]["ts"])
    body = _with_project(recent) if chat["id"] == UPDATES else recent
    resp = JSONResponse(body)
    if answering.is_answering(chat["id"]) or chat["id"] in _thinking:
        resp.headers["X-Jarvis-Answering"] = "true"
        info = _thinking.get(chat["id"])
        if info and info.get("step"):
            resp.headers["X-Jarvis-Step"] = info["step"]
    return resp


async def chat_thinking(req: Request):
    if not _authorized(req):
        return _deny(req)
    cid = req.path_params["chat"]
    info = _thinking.get(cid)
    is_ans = answering.is_answering(cid) or (info is not None)
    if not is_ans and not info:
        return JSONResponse({"answering": False, "step": "", "steps": [], "elapsed": 0.0})
    step = info.get("step", "Jarvis is thinking...") if info else "Jarvis is thinking..."
    steps = info.get("steps", []) if info else []
    started = info.get("started", time.time()) if info else time.time()
    elapsed = round(max(0.0, time.time() - started), 1)
    return JSONResponse({
        "answering": True,
        "step": step,
        "steps": steps,
        "started": started,
        "elapsed": elapsed,
    })


async def chat_stop(req: Request):
    if not _authorized(req):
        return _deny(req)
    cid = req.path_params["chat"]
    chat = load_chat(cid)
    brain = None
    if (_shared(chat) if chat else False) or (cid == UPDATES):
        brain = main_brain
    elif cid in _brains:
        brain = _brains[cid][0]

    stopped = False
    if brain:
        await brain.stop()
        stopped = True
    answering.clear_chat(cid)
    _thinking.pop(cid, None)
    return JSONResponse({"ok": True, "stopped": stopped})


async def upload(req: Request):
    """POST /api/uploads: one attached photo as the raw body; {name} to send with a message."""
    if not _authorized(req):
        return _deny(req)
    data = await req.body()
    if len(data) > UPLOAD_MAX:
        return JSONResponse({"error": "That image is too big (20 MB at most)."}, status_code=413)
    name = await asyncio.to_thread(save_upload, data)
    if not name:
        return JSONResponse({"error": "That isn't an image Jarvis can open."}, status_code=400)
    return JSONResponse({"name": name})


async def chat_delete(req: Request):
    """DELETE /api/chats/{chat}: delete a chat and stop any active brain for it."""
    if not _authorized(req):
        return _deny(req)
    cid = req.path_params["chat"]
    if cid == UPDATES:
        return JSONResponse({"error": "Notifications can't be deleted."}, status_code=400)
    if not load_chat(cid):
        return JSONResponse({"error": "no such chat"}, status_code=404)
    hit = _brains.pop(cid, None)
    if hit:
        await hit[0].stop()
    answering.clear_chat(cid)
    _thinking.pop(cid, None)
    delete_chat(cid)
    return JSONResponse({"ok": True, "id": cid})


async def move(req: Request):
    if not _authorized(req):
        return _deny(req)
    if not load_chat(req.path_params["chat"]):
        return JSONResponse({"error": "no such chat"}, status_code=404)
    moved = move_chat(req.path_params["chat"], str((await _json(req)).get("project") or ""))
    if not moved:
        return JSONResponse({"error": "That chat can't move there."}, status_code=400)
    return JSONResponse(_summary(moved))


async def chat_read(req: Request):
    """POST /api/chats/{chat}/read: marks a chat read up to ts across all of Sanjar's devices (ticket 9a3d81f1)."""
    if not _authorized(req):
        return _deny(req)
    chat = load_chat(req.path_params["chat"])
    if not chat:
        return JSONResponse({"error": "no such chat"}, status_code=404)
    body = await _json(req)
    ts = float(body.get("ts") or (chat["messages"][-1]["ts"] if chat["messages"] else time.time()))
    reads = save_read(chat["id"], ts)
    return JSONResponse({"ok": True, "chat": chat["id"], "last_read": reads.get(chat["id"], ts), "reads": reads})


async def voice(req: Request):
    if not _authorized(req):
        return _deny(req)
    chat = load_chat(req.path_params["chat"])
    if not chat:
        return JSONResponse({"error": "no such chat"}, status_code=404)
    audio = await req.body()
    if not audio or len(audio) > 25_000_000:
        return JSONResponse({"error": "no audio or too big"}, status_code=400)
    try:
        heard = (await transcribe_audio(audio) or "").strip()
    except TranscriptionFailed as e:                # our side failed, not the recording
        log.warning("app voice message: transcription failed: %s", e)
        return JSONResponse({"heard": "", "reply": {"role": "jarvis", "ts": time.time(),
                             "text": f"Transcribing that voice message failed on my side ({e}). Please try again, or type it."}})
    if not heard:
        return JSONResponse({"heard": "", "reply": {"role": "jarvis", "text": "That voice message was silent: no sound came through.",
                                                     "ts": time.time()}})
    return JSONResponse({"heard": heard, "reply": await ask(chat, heard, voice=True,
                                                           reply_to=req.query_params.get("reply_to"))})


async def call(ws: WebSocket):
    if not _authorized(ws):
        await ws.close(code=4401)
        return
    chat = load_chat(ws.query_params.get("chat", "")) or {"project": GENERAL, "id": ""}
    await ws.accept()
    if start_call is None:
        await ws.close(code=4503)
        return
    try:
        await start_call(ws, chat)
    except WebSocketDisconnect:
        pass
    except Exception:
        log.exception("app call failed")
        with contextlib.suppress(Exception):
            await ws.close(code=1011)


async def image(req: Request):
    """GET /api/images/{name}: an image from a chat message (same login as everything else)."""
    if not _authorized(req):
        return _deny(req)
    name = req.path_params["name"]
    path = IMAGES / name
    if not _IMAGE_NAME.match(name) or not path.is_file():
        return JSONResponse({"error": "no such image"}, status_code=404)
    return FileResponse(path, media_type="image/jpeg" if name.endswith(".jpg") else "image/png",
                        headers={"Cache-Control": "private, max-age=31536000, immutable"})


_RELEASE_FILE = re.compile(r"^jarvis-app-[0-9][0-9A-Za-z.]*\+[0-9]+\.apk$")


def latest_release() -> dict | None:
    """The published release, or None if there's nothing valid: no or bad latest.json, or the APK missing or of
    another size than it says. Never raises: the app keeps working without updates."""
    try:
        m = json.loads((RELEASES / "latest.json").read_text())
        ok = (isinstance(m.get("version_code"), int) and m["version_code"] >= 1 and isinstance(m.get("version_name"), str)
              and isinstance(m.get("file"), str) and _RELEASE_FILE.match(m["file"])
              and isinstance(m.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", m["sha256"])
              and isinstance(m.get("size_bytes"), int) and (RELEASES / m["file"]).stat().st_size == m["size_bytes"])
    except (OSError, ValueError, AttributeError):
        return None
    if not ok:
        log.warning("app release manifest unusable")
        return None
    return {k: m[k] for k in ("version_code", "version_name", "file", "sha256", "size_bytes")} | {"notes": str(m.get("notes") or "")[:500]}


async def app_latest(req: Request):
    if not _authorized(req):
        return _deny(req)
    release = latest_release()
    if not release:
        return Response(status_code=204)
    return JSONResponse({k: v for k, v in release.items() if k != "file"}, headers={"Cache-Control": "no-store"})


async def app_apk(req: Request):
    if not _authorized(req):
        return _deny(req)
    release = latest_release()
    if not release:
        return JSONResponse({"error": "No version is published."}, status_code=404)
    return FileResponse(RELEASES / release["file"], media_type="application/vnd.android.package-archive",
                        filename=release["file"], headers={"Cache-Control": "no-store"})


async def file_(req: Request):
    """GET /api/files/{name}: a file from a chat message, always as a download."""
    if not _authorized(req):
        return _deny(req)
    name = req.path_params["name"]
    path = FILES / name
    if not _FILE_NAME.match(name) or not path.is_file():
        return JSONResponse({"error": "no such file"}, status_code=404)
    return FileResponse(path, filename=name, headers={"X-Content-Type-Options": "nosniff",
                                                      "Content-Security-Policy": "sandbox"})


NOTIFY_WAIT = 25.0     # seconds a phone's waiting request is held open (under the tunnel's 100 s limit)


def _notify_signature() -> str:
    """Changes whenever the phone has something new to hear: a push, an answer note, or a read mark from any device."""
    parts = []
    for path in (READS, REPLIES, _path(UPDATES)):
        try:
            st = path.stat()
            parts.append(f"{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append("-")
    return "|".join(parts)


async def notifications_wait(req: Request):
    """GET /api/notifications/wait?rv=<last signature>: held open until something changes (ticket 6191ed9d), so the
    phone hears about a read mark made on the website within a second instead of at its next 15-minute poll."""
    if not _authorized(req):
        return _deny(req)
    rv = req.query_params.get("rv", "")
    sig = _notify_signature()
    deadline = time.monotonic() + NOTIFY_WAIT
    while rv and sig == rv and time.monotonic() < deadline:
        await asyncio.sleep(0.4)
        sig = _notify_signature()
    return JSONResponse({"rv": sig, "changed": bool(rv) and sig != rv})


async def notifications(req: Request):
    if not _authorized(req):
        return _deny(req)
    try:
        after = float(req.query_params.get("after") or 0)
    except ValueError:
        after = 0.0
    # for notifications only (the chats show the full text): previews, never credentials
    items = [{**m, "text": preview(m.get("text", ""))} for m in updates_since(after)]
    replies = [{**n, "text": preview(n.get("text", ""))} for n in replies_since(after)]
    reads = load_reads()
    chat = load_chat(UPDATES)
    updates_read = max(float(reads.get(UPDATES, 0.0)), float(chat.get("last_read", 0.0)) if chat else 0.0)
    unseen = [m["ts"] for m in (chat["messages"] if chat else [])
              if m.get("pushed") and not _is_update_read(m, updates_read, reads)]
    return JSONResponse({"chat": UPDATES, "title": UPDATES_TITLE, "items": items, "replies": replies,
                         "reads": reads, "unseen_updates": len(unseen), "unseen_ts": unseen})


async def _mac_session(req: Request) -> dict | None:
    """The login session allowed to control the Mac, or None.

    Sanjar hears about it once per device: the first time a login ever controls the Mac (ticket 54044803). Every
    login exists only because he typed a code Jarvis sent to his own Telegram, so alerting on each sitting only told
    him about himself; a new device (his, or one that got hold of a code) is the one thing worth telling. Someone
    at the Mac's own keyboard is the guard's job (core/guard.py), not this."""
    got = _bearer(req)
    if not got:
        return None
    h = _hash(got)
    hit = load_sessions().get(h)
    if hit is None:
        return None
    if not hit.get("mac_known"):
        where = "over the internet" if public(req) else "on the home network"
        log.warning("Mac remote control: first time from %s (%s)", hit.get("device"), _client(req))
        now = time.time()
        with _locked_sessions() as dst:
            store = _load_session_store(dst)
            cur = _extract_sessions(store)
            if h in cur and not cur[h].get("mac_known"):
                cur[h]["mac_known"] = now
                hit = dict(cur[h])
                _save_session_store(_build_session_store(cur, store), dst)
        _schedule_session_push()
        await _to_telegram(f"🖥 A new device is controlling the Mac: {hit.get('device', 'a device')}, {where} ({_client(req)}). "
                           "I'll only tell you once per device. If it isn't yours, send /logoutall here: it ends every "
                           "app and website login.")
    return hit


def _mac_denied(req):
    return _deny(req) if not _authorized(req) else JSONResponse(
        {"error": "Log in with a Telegram code to control the Mac."}, status_code=403)


async def _the_mac():
    """This Mac, or the Mac through the Mac link while a server runs Jarvis (ticket 757ea014); None = it's away."""
    if IS_MAC:
        return macremote.Local
    from . import maclink
    return macremote.Linked() if await maclink.available() else None


async def mac_screen(req: Request):
    if not await _mac_session(req):
        return _mac_denied(req)
    mac = await _the_mac()
    if mac is None:
        return JSONResponse({"error": f"Mac is offline (Jarvis is running on {NODE_NAME})."}, status_code=503)
    try:
        width = int(req.query_params.get("w") or 1280)
    except ValueError:
        width = 1280
    try:
        frame, w, h = await mac.screen(width)
    except Exception as e:
        return JSONResponse({"error": str(e)[:300]}, status_code=503)
    return Response(frame, media_type="image/jpeg", headers={
        "Cache-Control": "no-store", "X-Mac-Width": str(w), "X-Mac-Height": str(h)})


async def mac_input(req: Request):
    if not await _mac_session(req):
        return _mac_denied(req)
    mac = await _the_mac()
    if mac is None:
        return JSONResponse({"error": f"Mac is offline (Jarvis is running on {NODE_NAME})."}, status_code=503)
    body = await _json(req)
    if body.get("action") == "wake":
        await mac.wake()
        log.info("Mac remote: wake from %s", _client(req))
        return JSONResponse({"ok": True})
    try:
        err = await mac.do_input(body)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    log.info("Mac remote: %s from %s", body.get("action"), _client(req))     # never the typed text
    return JSONResponse({"error": err}, status_code=500) if err else JSONResponse({"ok": True})


async def mac_live(ws: WebSocket):
    if not await _mac_session(ws):
        await ws.close(code=4401 if not _authorized(ws) else 4403)
        return
    await ws.accept()
    mac = await _the_mac()
    if mac is None:
        with contextlib.suppress(Exception):
            await ws.send_text(json.dumps({"t": "error", "error": f"Mac is offline (Jarvis is running on {NODE_NAME})."}))
            await ws.close(code=4503)
        return
    log.info("Mac live view opened from %s", _client(ws))
    try:
        width = int(ws.query_params.get("w") or 1024)
        quality = float(ws.query_params.get("q") or 0.5)
    except ValueError:
        width, quality = 1024, 0.5
    try:
        await macremote.live(ws, width, quality, mac)
    except WebSocketDisconnect:
        pass
    except Exception:
        log.exception("Mac live view failed")
    finally:
        log.info("Mac live view closed")
        with contextlib.suppress(Exception):
            await ws.close()


async def workers(req: Request):
    if not _authorized(req):
        return _deny(req)
    if worker_status is None:
        return JSONResponse({"count": 0, "workers": [], "waiting": "", "error": "the ticket runner isn't up"})
    usagewatch.capture_loop()
    status = await asyncio.to_thread(worker_status)
    return JSONResponse({**status, "node": NODE_NAME})   # which server this Jarvis runs on, for the website


async def employees_status(req: Request):
    """GET /api/employees: every employee on the staff, busy with a running ticket or idle (docs/EMPLOYEES.md)."""
    if not _authorized(req):
        return _deny(req)
    snap = await asyncio.to_thread(worker_status) if worker_status else {"workers": []}
    rows = employees.status(snap.get("workers", []))
    busy = sum(r["state"] == "busy" for r in rows)
    return JSONResponse({"employees": rows, "busy": busy, "idle": len(rows) - busy, "at": time.time(),
                         "node": NODE_NAME, **({"error": "the ticket runner isn't up"} if worker_status is None else {})})


async def employee_detail(req: Request):
    """GET /api/employees/{id}: the employee's job, full rules, skills note and scrubbed memory (read-only)."""
    if not _authorized(req):
        return _deny(req)
    d = await asyncio.to_thread(employees.detail, req.path_params["id"])
    return JSONResponse(d) if d else JSONResponse({"error": "No such employee."}, status_code=404)


async def employee_history(req: Request):
    """GET /api/employees/{id}/history: the employee's latest tickets, newest first (History tab, ticket c66eff13)."""
    if not _authorized(req):
        return _deny(req)
    emp = req.path_params["id"]
    if not employees.get(emp):
        return JSONResponse({"error": "No such employee."}, status_code=404)
    return JSONResponse({"tickets": await asyncio.to_thread(story.history, employees.resolve(emp))})


async def ticket_story(req: Request):
    """GET /api/story/{ref}: the linked tickets of one piece of work with results, pictures and decisions
    ({story: null} when the ticket stands alone; core/story.py)."""
    if not _authorized(req):
        return _deny(req)
    ref = req.path_params["ref"].strip().lower()
    if not re.fullmatch(r"[0-9a-f]{8}", ref):
        return JSONResponse({"error": "no such ticket"}, status_code=404)
    return JSONResponse({"story": await asyncio.to_thread(story.story, ref)})


async def ticket_shot(req: Request):
    """GET /api/shots/{ref}/{name}: a picture a worker saved for the ticket (var/shots/<ref>/)."""
    if not _authorized(req):
        return _deny(req)
    ref, name = req.path_params["ref"].strip().lower(), req.path_params["name"]
    path = SHOTS / ref / name
    if not re.fullmatch(r"[0-9a-f]{8}", ref) or not story.PIC.match(name) or not path.is_file():
        return JSONResponse({"error": "no such picture"}, status_code=404)
    return FileResponse(path, headers={"Cache-Control": "private, max-age=3600"})


async def reviews_list(req: Request):
    """GET /api/reviews: the Code Reviewer's finished automatic reviews, newest first (ticket 14a4ca39)."""
    if not _authorized(req):
        return _deny(req)
    return JSONResponse({"reviews": await asyncio.to_thread(reviewlog.history)})


async def review_detail(req: Request):
    """GET /api/reviews/{ref}: one finished review with its full report."""
    if not _authorized(req):
        return _deny(req)
    d = await asyncio.to_thread(reviewlog.one, req.path_params["ref"])
    return JSONResponse(d) if d else JSONResponse({"error": "No such review."}, status_code=404)


async def accounts_switch(req: Request):
    """POST /api/accounts/switch {account?: email|#, engine?: claude|gemini|auto}: the same switch as the
    /account, /claude, /gemini, /engine chat commands (synced to every node); {reply} is the chat-style result."""
    if not _authorized(req):
        return _deny(req)
    try:
        data = await req.json()
    except ValueError:
        data = {}
    account = str(data.get("account") or "").strip()
    engine = str(data.get("engine") or "").strip().lower()
    if account:
        email, err = await asyncio.to_thread(accounts.resolve_account, account)
        if err or not email:
            return JSONResponse({"error": "That account isn't saved."}, status_code=400)
        text = f"/account {email}"
    elif engine in ("claude", "gemini", "auto"):
        text = "/engine auto" if engine == "auto" else f"/{engine}"
    else:
        return JSONResponse({"error": "needs an account or an engine (claude, gemini, auto)"}, status_code=400)
    reply = await chatcmd.execute(text)
    return JSONResponse({"reply": reply, "ok": not reply.lstrip().startswith("⚠️")})


def ticket_chat(t: board.Ticket, create: bool = False) -> str:
    """The app chat a "Needs me" question is answered in (ticket 4a33b149): the chat the ticket was filed from
    (core/origin.py), else the project's latest chat; create=True makes the project's updates chat if it has none.
    "" when there is none (and create is off)."""
    asked = origin.get(t.ref).get("chat", "")
    if asked and asked != UPDATES and load_chat(asked):
        return asked
    name = find_project(t.project)
    if not name or name == GENERAL:
        return ""
    if latest := chats_of(name):
        return latest[0]["id"]
    return new_chat(name, f"{name} updates")["id"] if create else ""


def _ticket_json(t: board.Ticket, with_chat: bool = False) -> dict:
    out = {"ref": t.ref, "project": t.project, "title": t.title, "status": t.status, "jarvis": t.jarvis,
           "note": t.note, "sprint": t.sprint, "due": t.due, "url": t.url, "edited": t.edited,
           "waits": board.waits_for(t) if t.jarvis == "Queued" else "", "employee": t.employee}
    if t.jarvis == "Needs me":
        out["question"] = t.note        # the question waiting for his answer (the runner keeps it in the note)
        if with_chat:
            out["chat"] = ticket_chat(t, create=True)
            out["chat_title"] = (load_chat(out["chat"]) or {}).get("title", "") if out["chat"] else ""
    return out


def _column_rank(name: str) -> tuple[int, str]:
    low = name.lower()
    rank = (0 if low in board.STAGE_NAMES["todo"] else 1 if low in board.STAGE_NAMES["doing"]
            else 4 if low in ("dropped", "cancelled", "canceled", "won't do") else 3 if low in board.FINISHED
            else 2)
    return rank, low


async def board_view(req: Request):
    if not _authorized(req):
        return _deny(req)
    if req.method == "POST":
        data = await req.json()
        project, title = data.get("project", ""), (data.get("title") or "").strip()
        if project not in board.boards() or not title:
            return JSONResponse({"error": "needs a known project and a title"}, status_code=400)
        who = employees.get(str(data.get("employee") or "")) if data.get("employee") else None
        t = await board.add_ticket(project, title, tickettext.typed_by_him(data.get("text") or "", "the app"), "the app",
                                   queued=bool(data.get("queue")), by_sanjar=True,
                                   employee=who["id"] if who else "")
        return JSONResponse({"ticket": _ticket_json(t)})
    project = req.query_params.get("project", "")
    if project not in board.boards():
        return JSONResponse({"error": "this project has no board"}, status_code=404)
    try:
        tickets = await board.all_tickets(project)
    except Exception as e:
        log.warning("board %s for the app: %s", project, str(e)[:200])
        return JSONResponse({"error": "That board can't be read right now."}, status_code=502)
    return JSONResponse({"project": project, "local": localboard.is_local(project),
                         "columns": sorted({t.status or "No status" for t in tickets}, key=_column_rank),
                         "tickets": [_ticket_json(t) for t in reversed(tickets)]})


async def ticket_view(req: Request):
    if not _authorized(req):
        return _deny(req)
    ref = req.path_params["ref"].strip().lower()
    t = await board.find_any(ref)
    if not t:
        return JSONResponse({"error": "no such ticket"}, status_code=404)
    if req.method == "GET":
        if localboard.is_local_page(t.page_id):
            d = localboard.details(ref)
            d["log"] = [{**l, "line": workerview.log_line(l["line"])} for l in d["log"]]   # no raw commands (ticket 309586a5)
            d["pictures"] = [{"name": n, "label": story.pic_label(n)} for n in story.pictures(ref)]
            return JSONResponse({"ticket": _ticket_json(t, True), **d})
        return JSONResponse({"ticket": _ticket_json(t, True), "text": "\n".join(await board.body_lines(t.page_id)), "log": []})
    data = await req.json()
    action = data.get("action")
    running = {w["ref"] for w in (await asyncio.to_thread(worker_status) if worker_status else {"workers": []})["workers"]}
    if action in ("queue", "unqueue", "done", "drop", "delete") and t.ref in running:
        return JSONResponse({"error": "Jarvis is working on this ticket right now."}, status_code=409)
    if action == "pause":
        if not runner_pause or not await asyncio.to_thread(runner_pause, t.ref):
            return JSONResponse({"error": "no worker is running on this ticket"}, status_code=409)
        return JSONResponse({"paused": t.ref})
    if action == "queue":
        await board.update(t, jarvis="Queued", note="queued from the app")
    elif action == "unqueue":
        await board.unqueue(t, "taken off in the app")
    elif action == "done":
        await board.mark_done(t, "marked done in the app")
    elif action == "drop":
        await board.drop(t, "dropped in the app")
    elif action == "delete" and localboard.is_local_page(t.page_id):
        localboard.delete(ref)
        return JSONResponse({"deleted": ref})
    elif action == "edit" and localboard.is_local_page(t.page_id):
        names = {"title": "title", "text": "body", "status": "status", "sprint": "sprint"}
        fields = {col: str(data[key]) for key, col in names.items() if key in data}
        if not fields or not fields.get("title", "x").strip():
            return JSONResponse({"error": "nothing to save"}, status_code=400)
        localboard.set_fields(ref, **fields)
    else:
        return JSONResponse({"error": f"can't {action} here"}, status_code=400)
    return JSONResponse({"ticket": _ticket_json(await board.find_any(ref) or t)})


async def health(req: Request):
    return JSONResponse({"ok": True, "authorized": _authorized(req), "login": True, "public": public(req),
                         "node": NODE_NAME})


async def website(req: Request):
    """The website's own files. No login here: they hold no data or secrets, the site logs in like the app."""
    name = WEB_FILES.get(req.path_params["name"])
    if not name:
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(WEB / name, headers=WEB_HEADERS)


app = Starlette(routes=[
    Route("/api/health", health),
    Route("/api/login/start", login_start, methods=["POST"]),
    Route("/api/login", login, methods=["POST"]),
    Route("/api/logout", logout, methods=["POST"]),
    Route("/api/projects", projects),
    Route("/api/projects/{name}/guide", project_guide),
    Route("/api/chats", chats, methods=["GET", "POST"]),
    Route("/api/chats/{chat}", chat_delete, methods=["DELETE"]),
    Route("/api/chats/{chat}/messages", messages, methods=["GET", "POST"]),
    Route("/api/chats/{chat}/thinking", chat_thinking),
    Route("/api/chats/{chat}/stop", chat_stop, methods=["POST"]),
    Route("/api/chats/{chat}/move", move, methods=["POST"]),
    Route("/api/chats/{chat}/read", chat_read, methods=["POST"]),
    Route("/api/chats/{chat}/voice", voice, methods=["POST"]),
    Route("/api/images/{name}", image),
    Route("/api/uploads", upload, methods=["POST"]),
    Route("/api/files/{name}", file_),
    Route("/api/notifications/wait", notifications_wait),
    Route("/api/notifications", notifications),
    Route("/api/board", board_view, methods=["GET", "POST"]),
    Route("/api/tickets/{ref}", ticket_view, methods=["GET", "POST"]),
    Route("/api/workers", workers),
    Route("/api/employees", employees_status),
    Route("/api/employees/{id}", employee_detail),
    Route("/api/employees/{id}/history", employee_history),
    Route("/api/story/{ref}", ticket_story),
    Route("/api/shots/{ref}/{name}", ticket_shot),
    Route("/api/reviews", reviews_list),
    Route("/api/reviews/{ref}", review_detail),
    Route("/api/accounts/switch", accounts_switch, methods=["POST"]),
    Route("/api/app/latest", app_latest),
    Route("/api/app/apk", app_apk),
    Route("/api/mac/screen", mac_screen),
    Route("/api/mac/input", mac_input, methods=["POST"]),
    WebSocketRoute("/api/mac/live", mac_live),
    WebSocketRoute("/api/call", call),
    Route("/{name:path}", website),
])


LOST_WITHIN = 3 * 3600


def tell_lost_answers(now: float | None = None) -> list[str]:
    """At start: a chat whose last message was already answered-again once (resume_lost_answers) and is STILL
    unanswered lost it twice: say so instead of looping on a message that may be what kills the process
    (ticket 11ff3b8a, 90e3ca19). Returns the chat ids told."""
    now = now or time.time()
    told = []
    for chat in _lost_chats(now, again=True):
        said = (chat["messages"][-1].get("text") or "your message").strip().replace("\n", " ")
        push(f"Sorry, I restarted before I could answer \"{said[:80]}{'…' if len(said) > 80 else ''}\". "
             "Please send it again.", chat["id"])
        told.append(chat["id"])
    if told:
        log.info("told %d chat(s) their last message lost its answer: %s", len(told), ", ".join(told))
    return told


def _lost_chats(now: float, again: bool = False) -> list[dict]:
    """Chats whose last message is his, recent and unanswered; again=False: never resumed, True: resumed once."""
    out = []
    for f in CHATS.glob("*.json") if CHATS.exists() else []:
        with contextlib.suppress(Exception):
            chat = json.loads(f.read_text())
            last = chat["messages"][-1] if chat.get("messages") else None
            if last and last.get("role") == "me" and now - last.get("ts", 0) < LOST_WITHIN \
                    and (last.get("resumed") == 1 if again else not last.get("resumed")):
                out.append(chat)
    return out


async def resume_lost_answers(now: float | None = None) -> list[str]:
    """At start: answer each chat's saved, unanswered last message once, without him resending it (ticket 90e3ca19:
    a restart made Jarvis ask him to send it again). The message is marked `resumed` and saved BEFORE answering, and
    the chat files sync between nodes, so the other node (or a second restart) sees it taken and doesn't answer it
    twice. Returns the chat ids resumed."""
    now = now or time.time()
    done = []
    for chat in _lost_chats(now):
        last = chat["messages"][-1]
        last["resumed"] = 1
        save_chat(chat)
        done.append(chat["id"])
        log.info("answering chat %s's saved message again after the restart", chat["id"])
        asyncio.create_task(_resume_one(chat, last))
    return done


async def _resume_one(chat: dict, last: dict) -> None:
    try:
        await ask(chat, last.get("text") or "", voice=bool(last.get("voice")), images=last.get("images") or [],
                  reply_to=(last.get("reply") or {}).get("ts"), resume=True,
                  ticket=(last.get("ticket") or {}).get("ref", ""))
    except Exception:
        log.exception("answering chat %s again after the restart failed", chat["id"])


async def serve() -> None:
    config = uvicorn.Config(app, host="0.0.0.0", port=PORT, log_level="warning", ws_max_size=4_000_000)
    server = uvicorn.Server(config)
    server.capture_signals = contextlib.nullcontext   # same reason as core/tools.py
    answering.clear()
    with contextlib.suppress(Exception):
        tell_lost_answers()                 # the ones already resumed once and lost again
        await resume_lost_answers()
    log.info("app server on port %s", PORT)
    await asyncio.gather(server.serve(), stop_idle_brains())
