"""Upwork job notices go through @findjob17_bot (the hunter's bot) instead of Jarvis's own chat (ticket 4310496f).

Outgoing: outbox.run hands every "New Upwork job (ref X)" note here. Incoming: poll() reads Sanjar's taps and words in
that bot and passes them to upwork.run, the same flow as the upwork_decide tool. Only OWNER_ID is listened to, and a
real "send" needs a second tap ("Yes, send") because it spends Connects.
Token: JOBS_BOT_TOKEN in Jarvis's .env, else HUNTER_BOT_TOKEN in upwork_job/.env. Never logged.
Jarvis is the bot's only poller (Telegram gives each update to whoever asks first), so the upwork_job hunter only sends
here. The ✅ Applied / ⏭ Skipped buttons on its job cards (`ap:<job id>` / `sk:<job id>`) are handled here too: they
only mark the job in the hunter's outcomes log, which is on the Mac (ticket e6531c48).
"""
import asyncio
import html
import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path

import httpx

from . import accounts, maclink, upwork
from .brain import BRAIN_MODEL
from .config import AGY_BRAIN_MODEL, AGY_CLI, DEV, IS_MAC, JARVIS_ENGINE, OWNER_ID
from .paths import VAR

log = logging.getLogger("jarvis.upwork_bot")
NOTICE = re.compile(r"^\s*New Upwork job \(ref ([^)\s]+)\)", re.I)
REF = re.compile(r"\bref\s+([^)\s]+)", re.I)
HUNTER_BUTTON = re.compile(r"(ap|sk):(~02\d{19})")     # strict: the id goes into a shell command on the Mac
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


PART = 3900                 # check.py's tell() cuts a long notice into parts of this many characters
CONTINUE_WITHIN = 180       # seconds: a part after a full-size part is the rest of that notice
_more_until = 0.0


def _to_me(note: dict) -> bool:
    # send_message.py always names the recipient (Sanjar's id), so "to" = Sanjar is still "no other recipient"
    return note.get("to") in (None, 0, "", OWNER_ID)


def is_notice(note: dict) -> bool:
    return (bool(NOTICE.match(note.get("text") or "")) and _to_me(note)
            and not note.get("file") and not note.get("files"))


def is_continuation(note: dict) -> bool:
    """The later part of a notice tell() split: no heading, but it follows a full-size part right away."""
    return (time.time() < _more_until and bool((note.get("text") or "").strip()) and _to_me(note)
            and not note.get("file") and not note.get("files") and not NOTICE.match(note.get("text") or ""))


def _expect_more(text: str) -> None:
    global _more_until
    _more_until = time.time() + CONTINUE_WITHIN if len(text) >= PART else 0.0


async def send_more(text: str) -> int:
    """Later part of a long notice: it joins the full text behind the 📄 button, nothing new is shown."""
    ref = _last_ref()
    if ref:
        _save_full(ref, _load_full(ref) + text)
    _expect_more(text)
    return 0


async def _api(method: str, **params) -> dict:
    async with httpx.AsyncClient(timeout=params.pop("_timeout", 30)) as c:
        r = await c.post(f"https://api.telegram.org/bot{token()}/{method}", json=params)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"{method}: {data.get('description')}")
    return data["result"]


def _keys(ref: str) -> dict:
    return {"inline_keyboard": [[{"text": "✅ Send", "callback_data": f"uw:ask:{ref}"},
                                 {"text": "⏭ Skip", "callback_data": f"uw:skip:{ref}"}],
                                [{"text": "📄 Full proposal", "callback_data": f"uw:full:{ref}"}]]}


PENDING = VAR / "state" / "upwork_pending.json"   # ref -> {sent, mid, busy, done}: when each job notice first went out
EXPIRE_AFTER = 24 * 3600      # a job nobody answered for a day is skipped (ticket 05eef54e)
BUSY_FOR = 3600               # a "Send?" question or a send in progress keeps the job from expiring this long
SWEEP_EVERY = 600
FULL = VAR / "state" / "upwork_full"      # the whole original notice per ref: the letter word for word, bid, Connects


def _field(text: str, name: str) -> str:
    m = re.search(rf"^{name}:[ \t]*(.+)$", text, re.M | re.I)
    return m.group(1).strip() if m else ""


def _clean_url(text: str) -> str:
    m = re.search(r"https?://\S+", text)
    return m.group(0).split("?")[0] if m else ""


def _short_title(title: str, limit: int = 60) -> str:
    title = re.sub(r"\s+", " ", title.replace("Make. com", "Make.com")).strip()
    if len(title) <= limit:
        return title
    cut = title[:limit].rsplit(" ", 1)[0].rstrip(" ,|-")
    return cut + "…"


SUMMARIES = VAR / "state" / "upwork_summary"      # quick summary per text (sha1), so a text is summarised once
SUMMARY_TIMEOUT = 90
SUMMARY_PROMPT = (
    "Below is an Upwork job notice or a proposal (cover letter and bid) written for it. Write a quick summary for the "
    "freelancer in 2-3 short lines of simple English: line 1 = what the job is (from the job text), line 2 = what the "
    "proposal says or offers (only if a letter or bid is in the text), optional line 3 = bid / budget. Use ONLY facts "
    "that are written in the text: invent nothing, no promises, no numbers that are not there. No markdown, no "
    "heading, no quotes. Each line starts with an emoji bullet like 📌, ✍️, 💰. Answer with the lines only.\n\n"
    "TEXT:\n{text}")


def _summary_path(text: str) -> Path:
    import hashlib
    return SUMMARIES / (hashlib.sha1(text.encode()).hexdigest()[:20] + ".txt")


async def _ask_summary(text: str) -> str:
    prompt = SUMMARY_PROMPT.format(text=text[:12000])
    for attempt in (0, 1):
        run_engine = accounts.active_engine(JARVIS_ENGINE)
        if run_engine == "antigravity":
            cmd = [AGY_CLI, "-p", prompt, "--model", AGY_BRAIN_MODEL, "--output-format", "json",
                   "--dangerously-skip-permissions"]
        else:
            cmd = ["claude", "-p", prompt, "--model", BRAIN_MODEL, "--output-format", "json", "--tools", "",
                   "--setting-sources", "", "--strict-mcp-config", "--no-session-persistence"]
        proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), SUMMARY_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        env = json.loads(out)
        if env.get("is_error") or env.get("status") == "ERROR":
            err = str(env.get("error") or env.get("result") or "")
            if attempt == 0 and run_engine == "antigravity" and accounts.LIMIT_TEXT.search(err):
                sw = await accounts.handle_usage_limit(accounts.active_email(), reason="upwork_summary_quota")
                if sw.switched or sw.fallback_engine == "claude":
                    continue
            raise RuntimeError(err[:200])
        return (env.get("response") or env.get("result") or "").strip()
    return ""


async def summarize(text: str) -> str:
    """2-3 plain lines on what the job is and what the proposal says, written by the model from the text only.
    Saved per text. "" when the model is unavailable: the text is then shown without a summary, never a made-up one."""
    path = _summary_path(text)
    try:
        return path.read_text()
    except OSError:
        pass
    try:
        out = "\n".join(l.strip() for l in (await _ask_summary(text)).splitlines() if l.strip())[:700]
    except Exception as e:
        log.warning("upwork bot: summary failed: %r", e)
        return ""
    if out:
        SUMMARIES.mkdir(parents=True, exist_ok=True)
        path.write_text(out)
    return out


QUOTE = 3500       # characters of the full text per message: fits one Telegram message with the summary on the first


def full_messages(text: str, summary: str = "") -> list[str]:
    """The text as Telegram HTML messages: the quick summary on top, the whole text word for word in collapsed quotes."""
    esc = html.escape
    head = (esc(summary) + "\n\n") if summary else ""
    parts = [text[i:i + QUOTE] for i in range(0, len(text), QUOTE)] or [""]
    out = []
    for n, part in enumerate(parts):
        label = "📄 Full text (tap to open)" if len(parts) == 1 else f"📄 Full text, part {n + 1} of {len(parts)} (tap to open)"
        out.append((head if n == 0 else "") + f"<blockquote expandable>{label}\n{esc(part)}</blockquote>")
    return out


async def show_full(text: str, **kw) -> None:
    """Send a proposal text the folded way; kw (the buttons) go on the last message."""
    msgs = full_messages(text, await summarize(text))
    for i, m in enumerate(msgs):
        await _api("sendMessage", chat_id=OWNER_ID, text=m, parse_mode="HTML", disable_web_page_preview=True,
                   **(kw if i == len(msgs) - 1 else {}))


def shorten(text: str, summary: str = "") -> str:
    """The glance version of a job notice, as Telegram HTML: key lines on top, the letter in a collapsed quote."""
    m = NOTICE.match(text)
    if not m:
        return text
    ref = m.group(1)
    title = text[m.end():].lstrip(": ").split("\n", 1)[0].strip()
    body = re.search(r"--- (?:the client gets|letter) ---\n(.*?)\n--- end ---", text, re.S)
    body = body.group(1) if body else ""
    letter = re.sub(r"^Cover letter:\s*", "", body.split("\n\nBid:")[0].strip())
    bid = _field(body, "Bid") or _field(text, "Bid")
    connects = re.sub(r"\s*\(balance[^)]*\)", "", _field(body, "Connects"))
    budget, props = _field(text, "Budget"), _field(text, "Proposals")
    budget = budget.split("|")[0].strip() if budget else ""
    cost = " · ".join(x for x in (f"Budget {budget}" if budget else "", f"Bid {bid}" if bid else "",
                                  f"{connects} Connects" if connects else "", f"{props} proposals" if props else "") if x)
    esc = html.escape
    lines = [f"🆕 {esc(_short_title(title))}  (ref {ref})"]
    if cost:
        lines.append(f"💰 {cost}")
    if why := _field(text, "Why"):
        lines.append(f"👍 {esc(why[:200])}")
    if know := _field(text, "Know before"):
        lines.append(f"⚠️ {esc(know[:200])}")
    if url := _clean_url(text):
        lines.append(f"🔗 {esc(url)}")
    if summary:
        lines.append(esc(summary))
    lines.append("Not sent.")
    if letter:
        room = 3300 - len("\n".join(lines))
        shown = letter if len(letter) <= room else letter[:room].rstrip() + "…"
        lines.append(f"<blockquote expandable>✍️ Proposal letter (tap to open)\n{esc(shown)}</blockquote>")
    return "\n".join(lines)


def _pending() -> dict:
    try:
        return json.loads(PENDING.read_text())
    except (OSError, ValueError):
        return {}


def _mark(ref: str, **fields) -> None:
    data = _pending()
    data.setdefault(ref, {}).update(fields)
    PENDING.parent.mkdir(parents=True, exist_ok=True)
    PENDING.write_text(json.dumps(data))


def mark_done(ref: str) -> None:
    """He sent or skipped it (button, words or chat tool): it never expires."""
    _mark(ref, done=True)


def _full_path(ref: str) -> Path:
    return FULL / f"{re.sub(r'[^A-Za-z0-9_-]', '', ref)}.txt"


def _first_sent(ref: str) -> float:
    """When the notice first went out: kept across a resend; for older ones, when its full text was first saved."""
    if (t := _pending().get(ref, {}).get("sent")):
        return t
    try:
        return _full_path(ref).stat().st_mtime
    except OSError:
        return time.time()


async def expire_old(now: float | None = None) -> list[str]:
    """Skip every job notice with no answer 24 hours after it was first sent: same as his Skip tap, never a send."""
    now = now or time.time()
    gone = []
    try:
        refs = [f.stem for f in FULL.glob("*.txt")]
    except OSError:
        return gone
    for ref in refs:
        info = _pending().get(ref, {})
        if info.get("done") or now - _first_sent(ref) < EXPIRE_AFTER or now - info.get("busy", 0) < BUSY_FOR:
            continue
        if not info.get("sent"):
            _mark(ref, sent=_first_sent(ref))
        res = await upwork.run("skip", ref)
        if not res.startswith("Skipped:"):      # act.py's only success answer: "Skipped: <title>. Nothing was sent..."
            log.warning("upwork bot: auto-skip %s not done: %s", ref, res[:200])
            continue
        mark_done(ref)
        gone.append(ref)
        log.info("upwork bot: %s skipped after a day with no answer", ref)
        if mid := info.get("mid"):
            try:
                await _api("editMessageReplyMarkup", chat_id=OWNER_ID, message_id=mid,
                           reply_markup={"inline_keyboard": [[{"text": "⏭ Skipped: no answer in a day", "callback_data": "noop"}]]})
            except Exception as e:
                log.warning("upwork bot: couldn't mark notice %s: %s", ref, e)
    return gone


def _save_full(ref: str, text: str) -> None:
    FULL.mkdir(parents=True, exist_ok=True)
    (FULL / f"{re.sub(r'[^A-Za-z0-9_-]', '', ref)}.txt").write_text(text)


def _load_full(ref: str) -> str:
    try:
        return (FULL / f"{re.sub(r'[^A-Za-z0-9_-]', '', ref)}.txt").read_text()
    except OSError:
        return ""


async def send_notice(text: str) -> int:
    """Show the job notice in the bot; returns the message id."""
    ref = NOTICE.match(text).group(1)
    first = _first_sent(ref) if _full_path(ref).exists() or _pending().get(ref, {}).get("sent") else time.time()
    _save_full(ref, text)
    msg = await _api("sendMessage", chat_id=OWNER_ID, text=shorten(text, await summarize(text)), parse_mode="HTML", reply_markup=_keys(ref),
                     disable_web_page_preview=True)
    _mark(ref, sent=first, mid=msg["message_id"], done=False)
    LAST.parent.mkdir(parents=True, exist_ok=True)
    LAST.write_text(json.dumps({"ref": ref}))
    _expect_more(text)
    return msg["message_id"]


def _last_ref() -> str:
    try:
        return json.loads(LAST.read_text()).get("ref", "")
    except (OSError, ValueError):
        return ""


async def _say(text: str, **kw):
    await _api("sendMessage", chat_id=OWNER_ID, text=text[:4000], **kw)


async def _on_mac(script: str) -> str:
    """Run a shell line on the Mac; its output. RuntimeError with the reason if it failed or the Mac is away."""
    if IS_MAC:
        from .mac import run_quick
        text = await run_quick(script)
    else:
        res = await maclink.call("run", timeout=40, script=script, language="shell")
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "no answer from the Mac")
        text = res.get("text") or ""
    if not text.startswith("exit 0"):
        error = re.search(r"^\w*Error: .*$", text, re.M)          # node prints a long stack after it
        raise RuntimeError((error.group(0) if error else text.strip()[-300:]) or "no answer from the Mac")
    return text


async def _hunter_button(cq: dict, act: str, job: str) -> None:
    """✅ Applied / ⏭ Skipped on a hunter job card: mark it in the outcomes log and redraw the hunter's dashboard.
    Nothing goes to Upwork."""
    word, other = ("applied", "skipped") if act == "ap" else ("skipped", "applied")
    try:
        await _on_mac("cd ~/dev/upwork_job/.claude/skills/upwork-hunter && "
                      f"node outcomes.mjs {word} '{job}' && {{ node dashboard.mjs >/dev/null 2>&1 || true; }}")
    except RuntimeError as e:
        log.warning("upwork bot: hunter button %s %s: %s", word, job, e)
        await _api("answerCallbackQuery", callback_query_id=cq["id"], text="Not saved")
        why = "that job isn't in the hunter's log" if "matched 0 entries" in str(e) else str(e)
        await _say(f"Not marked as {word}: {why}"[:600])         # the buttons stay, so he can tap again
        return
    log.info("upwork bot: hunter job %s marked %s", job, word)
    note = f"{'✅ Applied' if act == 'ap' else '⏭ Skipped'} · {datetime.now():%d %b, %H:%M}"
    await _api("answerCallbackQuery", callback_query_id=cq["id"], text=note)
    undo = {"text": f"↩️ undo → {other}", "callback_data": f"{'sk' if act == 'ap' else 'ap'}:{job}"}
    if mid := cq.get("message", {}).get("message_id"):
        await _api("editMessageReplyMarkup", chat_id=OWNER_ID, message_id=mid,
                   reply_markup={"inline_keyboard": [[{"text": note, "callback_data": "noop"}, undo]]})


async def handle_callback(cq: dict) -> None:
    if cq.get("from", {}).get("id") != OWNER_ID:
        return
    if m := HUNTER_BUTTON.fullmatch(cq.get("data") or ""):
        await _hunter_button(cq, *m.groups())
        return
    parts = (cq.get("data") or "").split(":", 2)
    if len(parts) != 3 or parts[0] != "uw":
        await _api("answerCallbackQuery", callback_query_id=cq["id"])
        return
    _, act, ref = parts
    await _api("answerCallbackQuery", callback_query_id=cq["id"])
    mid = cq.get("message", {}).get("message_id")
    if act in ("full", "ask"):        # the whole letter and bid, word for word (before any send)
        full = _load_full(ref) or "The full text isn't saved. Ask me to resend this job."
        await show_full(full)
    if act == "full":
        return
    if act == "ask":                  # a real send spends Connects: ask once more
        _mark(ref, busy=time.time())
        await _say(f"Send the proposal for ref {ref} to Upwork now? It spends Connects.",
                   reply_markup={"inline_keyboard": [[{"text": "Yes, send", "callback_data": f"uw:send:{ref}"},
                                                      {"text": "Cancel", "callback_data": f"uw:no:{ref}"}]]})
    elif act in ("send", "skip"):
        if mid:
            await _api("editMessageReplyMarkup", chat_id=OWNER_ID, message_id=mid, reply_markup={"inline_keyboard": []})
        log.info("upwork bot: %s %s (button)", act, ref)
        mark_done(ref)
        await _say(await upwork.run(act, ref))
    elif act == "no" and mid:
        _mark(ref, busy=0)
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
        mark_done(ref)
        await _say(await upwork.run("skip", ref))
    elif low in ("send", "yes", "send it"):
        _mark(ref, busy=time.time())
        await _say(f"Send the proposal for ref {ref} to Upwork now? It spends Connects.",
                   reply_markup={"inline_keyboard": [[{"text": "Yes, send", "callback_data": f"uw:send:{ref}"},
                                                      {"text": "Cancel", "callback_data": f"uw:no:{ref}"}]]})
    elif b := re.fullmatch(r"bid\s+\$?(\d+(?:\.\d+)?)", low):
        await show_full(await upwork.run("revise", ref, "", float(b.group(1))) + "\n\nNot sent. Tap Send when ready.", reply_markup=_keys(ref))
    elif low.startswith("letter:") and text[7:].strip():
        await show_full(await upwork.run("revise", ref, text[7:].strip(), 0) + "\n\nNot sent. Tap Send when ready.", reply_markup=_keys(ref))
    else:
        await _say("Not clear what to change. " + HELP)


async def poll() -> None:
    """Forever: read the bot's updates. Does nothing without a token."""
    if not token():
        log.info("upwork bot: no token, notices stay in Jarvis's chat")
        return
    asyncio.create_task(_sweep_forever())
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


async def _sweep_forever() -> None:
    while True:
        try:
            await expire_old()
        except Exception:
            log.exception("upwork bot: expiry sweep failed")
        await asyncio.sleep(SWEEP_EVERY)
