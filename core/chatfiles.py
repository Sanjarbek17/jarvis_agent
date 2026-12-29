"""Look up, download, and re-send files/attachments from Sanjar & Jarvis's own Telegram chat (ticket 6ab19561).

`core/received.py` intentionally skips Sanjar's own chat (`OWNER_ID`), so Jarvis's brain previously had no way to
search or re-send attachments previously sent in the main Telegram thread. This module reads the attachment history
of that private chat directly from Telegram, re-sends any item back to Telegram (or into the active Jarvis app chat),
and can save a copy under `var/state/inbox/history/` for inspection.
"""
import inspect
import logging
import re
import time
from pathlib import Path

from telethon.tl import types

from .config import INBOX

log = logging.getLogger("jarvis.chatfiles")

HISTORY_DIR = INBOX / "history"
MAX_DOWNLOAD = 50 * 1024 * 1024
APP_FILE_MAX = 500_000_000
DEFAULT_LIMIT = 20
MAX_LIMIT = 50

_KIND_ALIASES = {
    "": "",
    "all": "",
    "any": "",
    "doc": "document",
    "docs": "document",
    "document": "document",
    "documents": "document",
    "file": "document",
    "files": "document",
    "photo": "photo",
    "photos": "photo",
    "image": "photo",
    "images": "photo",
    "img": "photo",
    "pic": "photo",
    "pics": "photo",
    "picture": "photo",
    "pictures": "photo",
    "video": "video",
    "videos": "video",
    "vid": "video",
    "voice": "voice",
    "voices": "voice",
    "voicenote": "voice",
    "voice_note": "voice",
    "audio": "audio",
    "music": "audio",
    "song": "audio",
    "songs": "audio",
    "sticker": "sticker",
    "stickers": "sticker",
}

_SENDER_ALIASES = {
    "": "",
    "all": "",
    "any": "",
    "both": "",
    "sanjar": "sanjar",
    "me": "sanjar",
    "owner": "sanjar",
    "user": "sanjar",
    "him": "sanjar",
    "incoming": "sanjar",
    "jarvis": "jarvis",
    "you": "jarvis",
    "bot": "jarvis",
    "assistant": "jarvis",
    "outgoing": "jarvis",
}

_FALLBACK_EXT = {
    "photo": ".jpg",
    "voice": ".ogg",
    "video": ".mp4",
    "video_note": ".mp4",
    "audio": ".mp3",
    "sticker": ".webp",
}


def _fmt_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size // 1024} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _msg_ts(m) -> float:
    d = getattr(m, "date", None)
    return d.timestamp() if d else 0.0


def _fmt_when(m) -> str:
    d = getattr(m, "date", None)
    if not d:
        return "?"
    return f"{d.astimezone():%Y-%m-%d %H:%M}" if d.tzinfo else f"{d:%Y-%m-%d %H:%M}"


def describe_attachment(m) -> dict | None:
    """Return metadata for a message's file/attachment, or None if there is none (or only a web preview)."""
    if getattr(m, "web_preview", None) is not None:
        return None
    sticker = getattr(m, "sticker", None)
    voice = getattr(m, "voice", None)
    video_note = getattr(m, "video_note", None)
    video = getattr(m, "video", None)
    audio = getattr(m, "audio", None)
    photo = getattr(m, "photo", None)
    document = getattr(m, "document", None)

    if sticker:
        kind = "sticker"
    elif voice:
        kind = "voice"
    elif video_note:
        kind = "video_note"
    elif video:
        kind = "video"
    elif audio:
        kind = "audio"
    elif photo and not document:
        kind = "photo"
    elif document:
        kind = "document"
    else:
        return None

    f = getattr(m, "file", None)
    ext = (getattr(f, "ext", None) or "") if f else ""
    if not ext:
        ext = _FALLBACK_EXT.get(kind, "")
    raw_name = getattr(f, "name", None) if f else None
    name = Path(raw_name).name if raw_name else f"{m.id}{ext}"
    size = int(getattr(f, "size", None) or 0) if f else 0
    mime = (getattr(f, "mime_type", None) or "") if f else ""
    return {"kind": kind, "name": name, "size": size, "mime": mime}


def _filters_for_kind(kind: str) -> list:
    if kind in ("document", "sticker"):
        return [types.InputMessagesFilterDocument]
    if kind == "photo":
        return [types.InputMessagesFilterPhotos]
    if kind == "video":
        return [types.InputMessagesFilterPhotoVideo]
    if kind == "voice":
        return [types.InputMessagesFilterRoundVoice]
    if kind == "audio":
        return [types.InputMessagesFilterMusic, types.InputMessagesFilterRoundVoice]
    return [
        types.InputMessagesFilterDocument,
        types.InputMessagesFilterPhotoVideo,
        types.InputMessagesFilterMusic,
        types.InputMessagesFilterRoundVoice,
    ]


def _kind_matches(actual: str, wanted: str) -> bool:
    if not wanted:
        return actual != "sticker"
    if wanted == "video":
        return actual in ("video", "video_note")
    if wanted == "voice":
        return actual in ("voice", "video_note")
    if wanted == "audio":
        return actual in ("audio", "voice")
    return actual == wanted


def _accepts_filter(tg) -> bool:
    try:
        sig = inspect.signature(tg.iter_messages)
    except (TypeError, ValueError):
        return True
    return "filter" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


async def listing(
    tg,
    owner_id: int,
    query: str = "",
    days: int = 0,
    sender: str = "",
    kind: str = "",
    limit: int = DEFAULT_LIMIT,
) -> str:
    """List files/attachments previously sent in Sanjar & Jarvis's own Telegram chat."""
    norm_kind = _KIND_ALIASES.get((kind or "").strip().lower())
    if norm_kind is None:
        return f"Unknown kind filter {kind!r}. Use 'document', 'photo', 'video', 'voice', 'audio', 'sticker', or ''."
    norm_sender = _SENDER_ALIASES.get((sender or "").strip().lower())
    if norm_sender is None:
        return f"Unknown sender filter {sender!r}. Use 'sanjar', 'jarvis', or ''."

    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    days = max(0, int(days or 0))
    since = (time.time() - days * 86400) if days > 0 else 0.0
    tokens = (query or "").strip().lower().split()
    use_filter = _accepts_filter(tg)
    scan_limit = 400 if (not use_filter or tokens or norm_sender or norm_kind == "video") else max(limit * 2, 40)
    filter_list = _filters_for_kind(norm_kind) if use_filter else [None]

    seen_ids: set[int] = set()
    matches: list[dict] = []

    for flt_cls in filter_list:
        kwargs = {"limit": scan_limit}
        if flt_cls is not None:
            kwargs["filter"] = flt_cls()
        async for m in tg.iter_messages(owner_id, **kwargs):
            ts = _msg_ts(m)
            if since and ts and ts < since:
                break
            if m.id in seen_ids:
                continue
            seen_ids.add(m.id)

            info = describe_attachment(m)
            if not info or not _kind_matches(info["kind"], norm_kind):
                continue
            is_jarvis = bool(getattr(m, "out", False))
            if norm_sender == "jarvis" and not is_jarvis:
                continue
            if norm_sender == "sanjar" and is_jarvis:
                continue

            raw_text = (getattr(m, "raw_text", None) or "").strip()
            if tokens:
                haystack = f"{info['name']} {info['kind']} {info['mime']} {raw_text}".lower()
                if not all(tok in haystack for tok in tokens):
                    continue

            matches.append({
                "id": m.id,
                "ts": ts,
                "when": _fmt_when(m),
                "who": "Jarvis" if is_jarvis else "Sanjar",
                "kind": info["kind"],
                "name": info["name"],
                "size": info["size"],
                "text": " ".join(raw_text.split())[:160],
            })

    if not matches:
        filters = []
        if tokens:
            filters.append(f"query={query!r}")
        if days > 0:
            filters.append(f"last {days} day(s)")
        if norm_sender:
            filters.append(f"sender={norm_sender}")
        if norm_kind:
            filters.append(f"kind={norm_kind}")
        detail = f" ({', '.join(filters)})" if filters else ""
        return f"No matching files or attachments found in Sanjar & Jarvis's Telegram chat{detail}."

    matches.sort(key=lambda item: (item["ts"], item["id"]), reverse=True)
    shown = matches[:limit]
    lines = [f"Telegram chat files/attachments (newest first, {len(shown)} shown):"]
    for item in shown:
        line = f"- id={item['id']} | {item['when']} | {item['who']} | {item['kind']} | {item['name']} ({_fmt_size(item['size'])})"
        if item["text"]:
            line += f" | {item['text']!r}"
        lines.append(line)
    return "\n".join(lines)


async def _fetch_owner_message(tg, owner_id: int, message_id: int):
    if message_id <= 0:
        return None, None, "Provide a valid positive message_id."
    msg = await tg.get_messages(owner_id, ids=message_id)
    if msg is None:
        return None, None, f"Message id={message_id} was not found in our Telegram chat."
    chat_id = getattr(msg, "chat_id", None)
    if chat_id is not None and chat_id != owner_id:
        return None, None, f"Message id={message_id} is not from Sanjar's Telegram chat."
    info = describe_attachment(msg)
    if info is None:
        return None, None, f"Message id={message_id} has no file or attachment."
    return msg, info, ""


async def _save_message_file(tg, msg, info: dict, max_bytes: int = MAX_DOWNLOAD) -> tuple[Path | None, str]:
    if info["size"] > max_bytes:
        return None, f"{info['name']} is {_fmt_size(info['size'])}, over the {_fmt_size(max_bytes)} download limit."
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[/\\:\x00]", "_", info["name"])
    if safe in ("", ".", ".."):
        safe = str(msg.id)
    # One folder per message keeps messages apart while the file keeps its exact original name
    # (the app and Telegram show the file's own name, so a "<id>_" prefix would leak into it).
    path = HISTORY_DIR / str(msg.id) / safe
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.stat().st_size == 0:
        if hasattr(tg, "download_media"):
            await tg.download_media(msg, file=str(path))
        else:
            await msg.download_media(file=str(path))
    if not path.exists():
        return None, f"Failed to download {info['name']} from message id={msg.id}."
    return path, ""


async def download(tg, owner_id: int, message_id: int) -> str:
    """Download an attachment from Sanjar & Jarvis's Telegram chat to var/state/inbox/history/."""
    msg, info, err = await _fetch_owner_message(tg, owner_id, int(message_id or 0))
    if err:
        return err
    path, dl_err = await _save_message_file(tg, msg, info, max_bytes=MAX_DOWNLOAD)
    if dl_err:
        return dl_err
    size = path.stat().st_size if path.exists() else info["size"]
    return f"Downloaded {info['name']} ({_fmt_size(size)}) from message id={message_id} to {path}"


async def _send_path(
    tg,
    owner_id: int,
    path: Path,
    name: str,
    size: int,
    caption: str,
    send_to_app: bool,
    app_chat_id: str,
    as_document: bool,
    push_to_app,
    source_desc: str,
) -> str:
    if send_to_app and push_to_app is not None:
        if size > APP_FILE_MAX:
            await tg.send_file(owner_id, str(path), caption=caption[:1000], force_document=bool(as_document))
            return f"{name} ({_fmt_size(size)}) is too large for the app (>500 MB), so I sent it to Sanjar on Telegram ({source_desc})."
        await push_to_app(path, caption or name, app_chat_id)
        where = "this app chat" if app_chat_id else "Updates in the app"
        return f"Sent {name} ({_fmt_size(size)}) to {where} ({source_desc})."
    await tg.send_file(owner_id, str(path), caption=caption[:1000], force_document=bool(as_document))
    return f"Re-sent {name} ({_fmt_size(size)}) to Sanjar on Telegram ({source_desc})."


async def resend(
    tg,
    owner_id: int,
    message_id: int = 0,
    file_path: str = "",
    caption: str = "",
    target: str = "auto",
    as_document: bool = False,
    origin_info: dict | None = None,
    push_to_app=None,
) -> str:
    """Re-send a file/attachment from Sanjar's Telegram chat history (by message_id) or from var/state/inbox."""
    norm_target = (target or "auto").strip().lower()
    if norm_target not in ("auto", "telegram", "app"):
        return f"Unknown target {target!r}. Use 'auto', 'telegram', or 'app'."

    in_app = bool(origin_info and origin_info.get("channel") == "app")
    send_to_app = (norm_target == "app") or (norm_target == "auto" and in_app)
    app_chat_id = (origin_info or {}).get("chat", "") if in_app else ""
    cap = (caption or "").strip()[:1000]

    mid = int(message_id or 0)
    if mid > 0:
        msg, info, err = await _fetch_owner_message(tg, owner_id, mid)
        if err:
            return err
        source_desc = f"from message id={mid}, originally sent {_fmt_when(msg)}"
        if send_to_app and push_to_app is not None:
            if info["size"] > APP_FILE_MAX:
                media = getattr(msg, "media", None) or getattr(msg, "document", None) or getattr(msg, "photo", None) or msg
                await tg.send_file(owner_id, media, caption=cap, force_document=bool(as_document))
                return (f"{info['name']} ({_fmt_size(info['size'])}) is too large for the app (>500 MB), "
                        f"so I re-sent it to Sanjar on Telegram ({source_desc}).")
            path, dl_err = await _save_message_file(tg, msg, info, max_bytes=APP_FILE_MAX)
            if dl_err:
                return dl_err
            await push_to_app(path, cap or info["name"], app_chat_id)
            where = "this app chat" if app_chat_id else "Updates in the app"
            return f"Sent {info['name']} ({_fmt_size(info['size'])}) to {where} ({source_desc})."

        # Telethon's InputMediaPhoto ignores force_document=True; download & re-upload only when converting photo -> doc.
        if as_document and info["kind"] == "photo" and not getattr(msg, "document", None):
            path, dl_err = await _save_message_file(tg, msg, info, max_bytes=APP_FILE_MAX)
            if dl_err:
                return dl_err
            await tg.send_file(owner_id, str(path), caption=cap, force_document=True)
        else:
            media = getattr(msg, "media", None) or getattr(msg, "document", None) or getattr(msg, "photo", None) or msg
            await tg.send_file(owner_id, media, caption=cap, force_document=bool(as_document))
        return f"Re-sent {info['name']} ({_fmt_size(info['size'])}) to Sanjar on Telegram ({source_desc})."

    fp = (file_path or "").strip()
    if fp:
        p = Path(fp).expanduser().resolve()
        inbox_root = INBOX.resolve()
        if inbox_root not in p.parents:
            return ("Only files saved under var/state/inbox can be sent by file_path; "
                    "use telegram_chat_files to look up files from our Telegram chat by message_id.")
        if not p.is_file():
            return f"No such file in inbox: {p}"
        return await _send_path(
            tg,
            owner_id,
            p,
            p.name,
            p.stat().st_size,
            cap,
            send_to_app,
            app_chat_id,
            as_document,
            push_to_app,
            f"from inbox {p.name}",
        )

    return "Provide message_id (from telegram_chat_files) or a saved var/state/inbox file_path to re-send."
