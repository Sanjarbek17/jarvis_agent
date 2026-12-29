"""Upwork job notices go through @findjob17_bot (the hunter's bot) instead of Jarvis's own chat (ticket 4310496f).

Outgoing: outbox.run hands every "New Upwork job (ref X)" note here. Incoming: poll() reads Sanjar's taps and words in
that bot and passes them to upwork.run, the same flow as the upwork_decide tool. Only OWNER_ID is listened to, and a
real "send" needs a second tap ("Yes, send") because it spends Connects.
Token: JOBS_BOT_TOKEN in Jarvis's .env, else HUNTER_BOT_TOKEN in upwork_job/.env. Never logged.
NOTE: the upwork_job hunter also polls this bot (once a minute, notify.mjs poll). Updates are taken by whoever asks
first, so Jarvis long-polls and wins; the hunter's own ✅/⏭ buttons on its job cards are then not seen by it.
"""
import asyncio
import json
import logging
import os
import re
from pathlib import Path

import httpx

from . import upwork
from .config import DEV, OWNER_ID
from .paths import VAR

log = logging.getLogger("jarvis.upwork_bot")
NOTICE = re.compile(r"^\s*New Upwork job \(ref ([^)\s]+)\)", re.I)
REF = re.compile(r"\bref\s+([^)\s]+)", re.I)
LAST = VAR / "state" / "upwork_bot_last.json"
HELP = ("Tap Send / Skip on a job, or write: send, skip, bid 15, or letter: <the whole new letter>. "
        "Reply to a job message to pick which one.")


def token() -> str:
    t = os.environ.get("JOBS_BOT_TOKEN", "").strip()
    if t:
        return t
    try:
        for line in (DEV / "upwork_job" / ".env").read_text().splitlines():
            if line.startswith("HUNTER_BOT_TOKEN="):
                return line.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        pass
    return ""


def is_notice(note: dict) -> bool:
    return bool(NOTICE.match(note.get("text") or "")) and not note.get("to") and not note.get("file") and not note.get("files")


async def _api(method: str, **params) -> dict:
    async with httpx.AsyncClient(timeout=params.pop("_timeout", 30)) as c:
        r = await c.post(f"https://api.telegram.org/bot{token()}/{method}", json=params)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"{method}: {data.get('description')}")
    return data["result"]


def _keys(ref: str) -> dict:
    return {"inline_keyboard": [[{"text": "✅ Send", "callback_data": f"uw:ask:{ref}"},
                                 {"text": "⏭ Skip", "callback_data": f"uw:skip:{ref}"}]]}


async def send_notice(text: str) -> int:
    """Show the job notice in the bot; returns the message id."""
    ref = NOTICE.match(text).group(1)
    msg = await _api("sendMessage", chat_id=OWNER_ID, text=text[:4000], reply_markup=_keys(ref),
                     disable_web_page_preview=True)
    LAST.parent.mkdir(parents=True, exist_ok=True)
    LAST.write_text(json.dumps({"ref": ref}))
    return msg["message_id"]


def _last_ref() -> str:
    try:
        return json.loads(LAST.read_text()).get("ref", "")
    except (OSError, ValueError):
        return ""


async def _say(text: str, **kw):
    await _api("sendMessage", chat_id=OWNER_ID, text=text[:4000], **kw)


async def handle_callback(cq: dict) -> None:
    if cq.get("from", {}).get("id") != OWNER_ID:
        return
    parts = (cq.get("data") or "").split(":", 2)
    if len(parts) != 3 or parts[0] != "uw":
        await _api("answerCallbackQuery", callback_query_id=cq["id"])
        return
    _, act, ref = parts
    await _api("answerCallbackQuery", callback_query_id=cq["id"])
    mid = cq.get("message", {}).get("message_id")
    if act == "ask":                  # a real send spends Connects: ask once more
        await _say(f"Send the proposal for ref {ref} to Upwork now? It spends Connects.",
                   reply_markup={"inline_keyboard": [[{"text": "Yes, send", "callback_data": f"uw:send:{ref}"},
                                                      {"text": "Cancel", "callback_data": f"uw:no:{ref}"}]]})
    elif act in ("send", "skip"):
        if mid:
            await _api("editMessageReplyMarkup", chat_id=OWNER_ID, message_id=mid, reply_markup={"inline_keyboard": []})
        log.info("upwork bot: %s %s (button)", act, ref)
        await _say(await upwork.run(act, ref))
    elif act == "no" and mid:
        await _api("editMessageReplyMarkup", chat_id=OWNER_ID, message_id=mid, reply_markup={"inline_keyboard": []})
        await _say("Cancelled, nothing sent.")


async def handle_message(m: dict) -> None:
    if m.get("from", {}).get("id") != OWNER_ID or m.get("chat", {}).get("id") != OWNER_ID:
        return
    text = (m.get("text") or "").strip()
    if not text or text.startswith("/start"):
        await _say(HELP)
        return
    replied = REF.search((m.get("reply_to_message") or {}).get("text") or "")
    ref = replied.group(1) if replied else _last_ref()
    low = text.lower()
    if not ref:
        await _say("No job waiting that I know of. " + HELP)
    elif low in ("skip", "no", "declined"):
        await _say(await upwork.run("skip", ref))
    elif low in ("send", "yes", "send it"):
        await _say(f"Send the proposal for ref {ref} to Upwork now? It spends Connects.",
                   reply_markup={"inline_keyboard": [[{"text": "Yes, send", "callback_data": f"uw:send:{ref}"},
                                                      {"text": "Cancel", "callback_data": f"uw:no:{ref}"}]]})
    elif b := re.fullmatch(r"bid\s+\$?(\d+(?:\.\d+)?)", low):
        await _say(await upwork.run("revise", ref, "", float(b.group(1))) + "\n\nNot sent. Tap Send when ready.", reply_markup=_keys(ref))
    elif low.startswith("letter:") and text[7:].strip():
        await _say(await upwork.run("revise", ref, text[7:].strip(), 0) + "\n\nNot sent. Tap Send when ready.", reply_markup=_keys(ref))
    else:
        await _say("Not clear what to change. " + HELP)


async def poll() -> None:
    """Forever: read the bot's updates. Does nothing without a token."""
    if not token():
        log.info("upwork bot: no token, notices stay in Jarvis's chat")
        return
    offset = 0
    while True:
        try:
            for u in await _api("getUpdates", offset=offset, timeout=25, _timeout=40,
                                allowed_updates=["message", "callback_query"]):
                offset = u["update_id"] + 1
                try:
                    if "callback_query" in u:
                        await handle_callback(u["callback_query"])
                    elif "message" in u:
                        await handle_message(u["message"])
                except Exception:
                    log.exception("upwork bot update failed")
        except Exception as e:
            log.warning("upwork bot poll: %s", str(e).replace(token(), "***"))
            await asyncio.sleep(10)
