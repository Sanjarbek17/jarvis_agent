"""Sanjar's Telegram blog @sanjarbek1718: two drafts a week, each posted only after his own OK (ticket c558983c).

run_forever() files a writing ticket on the "Blog" board at every slot (SLOTS). Its worker writes the post and hands it in
with scripts/blog.py; the outbox note reaches submit() here, which shows Sanjar the exact text. His answer comes through the
lead's blog_decide tool: approve() posts that very text from Jarvis's account, change() gets a new version made and shown,
skip() ends it. Workers can only hand in and list drafts: nothing outside the lead's tool can post to the channel.

State (var/state/blog.json) is written only by the running Jarvis and synced to the standby servers like the rest of
var/state, so a restart or a failover keeps the drafts and never files a slot twice.
"""
import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from telethon import utils

from . import employees, localboard, logmask, origin
from .config import HERE, PROJECTS, STATE, project_stopped, reload_projects

log = logging.getLogger("jarvis.blog")
PROJECT = "Blog"
CHANNEL = "sanjarbek1718"
CHANNEL_ID = 2670359270     # the same channel by number (Telethon also writes it as -100<id>)
FILE = STATE / "blog.json"
TZ = ZoneInfo("Asia/Tashkent")
SLOTS = (1, 4)              # Tuesday and Friday...
SLOT_HOUR = 10              # ...at 10:00 in Tashkent the writing starts; the draft reaches him a little later
MAX_WAITING = 2             # with this many drafts unanswered he gets a reminder instead of one more
MIN_LEN, MAX_LEN = 200, 3500    # one Telegram message holds 4096, and his copy has a heading too
WRITER = "researcher"       # finds the facts in the projects' files and cites them
OPEN = ("waiting", "changing", "publishing")
DIRECTION = "how to get reliable work out of AI agents"     # what the channel teaches, chosen by Sanjar (ticket 20a5043f)

_lock = asyncio.Lock()
_tg = None
_owner = 0
_told = lambda ref, version, text: None     # jarvis.py: the app's copy and a note for the chat brain


# --- state ---------------------------------------------------------------------------------

def load() -> dict:
    try:
        return json.loads(FILE.read_text())
    except FileNotFoundError:
        return {"last_slot": "", "seq": 0, "drafts": {}}
    # a broken file raises: starting over would forget what was published


def _save(data: dict) -> None:
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    tmp.replace(FILE)


def _find(data: dict, ref: str) -> tuple[str, dict | None]:
    ref = ref.strip().upper()
    return ref, data["drafts"].get(ref)


# --- what may not be in a post ---------------------------------------------------------------

_PRIVATE = (
    (re.compile(r"[\w.+-]+@[\w-]+\.\w{2,}"), "an email address"),
    (re.compile(r"\+?998[\s()-]*\d{2}[\s()-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}"), "a phone number"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "an IP address"),
    (re.compile(r"/home/\w+|/Users/\w+"), "a path on his machines"),
    (re.compile(r"[\w-]+\.(?:sanjarbek17|bhgroup)\.uz", re.I), "an address of his servers"),
    (re.compile(r"Obod\s+Mahalla|EduPulse|BH\s?Group|\bTheater\b|madaniyat-portal", re.I),
     "a project with real users or a client"),
)
_CYRILLIC = re.compile(r"[\u0400-\u04FF]")


def private_bits(text: str) -> str:
    """What in the text may never be published ("" = nothing found). Never repeats the value itself."""
    for name in {n for value, n in logmask.table() if value in text}:
        return f"a secret value ({name})"
    return next((what for rx, what in _PRIVATE if rx.search(text)), "")


def problem(text: str) -> str:
    """Why a worker's text can't be a draft ("" = fine)."""
    if not MIN_LEN <= len(text) <= MAX_LEN:
        return f"the post has {len(text)} characters; it must be {MIN_LEN} to {MAX_LEN}"
    if _CYRILLIC.search(text):
        return "it has Cyrillic letters; the posts are in Uzbek in Latin script"
    if bad := private_bits(text):
        return f"it contains {bad}"
    return ""


# --- drafts ------------------------------------------------------------------------------------

def shown(ref: str, version: int, text: str) -> str:
    return (f"📝 Blog draft {ref}, version {version}. Not posted: it goes to @{CHANNEL} only when you approve it.\n"
            f"Answer: ok / what to change / skip\n\n———\n\n{text}")


async def _show(data: dict, ref: str, text: str) -> int:
    """Send him a new version of `ref`; it counts (and can be approved) only once he really got it."""
    d = data["drafts"][ref]
    version = len(d["versions"]) + 1
    msg = await _tg.send_message(_owner, shown(ref, version, text), parse_mode=None, link_preview=False)
    d["versions"].append({"text": text, "at": time.time(), "message_id": msg.id})
    d["status"] = "waiting"
    _save(data)
    try:
        _told(ref, version, text)
    except Exception:
        log.exception("telling the app and the chat about draft %s failed", ref)
    return version


async def submit(note: dict) -> dict:
    """A worker's request from the outbox: hand in a draft (a new one, or a new version of `ref`) or list them."""
    if note.get("action") == "list":
        return {"ok": True, "blog": listing()}
    text, title = str(note.get("text") or "").strip(), str(note.get("title") or "").strip()
    if not title:
        return {"ok": False, "error": "a title is needed (the topic, for the list of past posts)"}
    if why := problem(text):
        return {"ok": False, "error": f"not sent: {why}"}
    async with _lock:
        data = load()
        if note.get("ref"):
            ref, d = _find(data, str(note["ref"]))
            if not d:
                return {"ok": False, "error": f"no draft {ref}"}
            if d["status"] != "changing":
                return {"ok": False, "error": f"draft {ref} is {d['status']}; no new version was asked for"}
            d["title"] = title
        else:
            if any(d["versions"] and d["versions"][-1]["text"] == text for d in data["drafts"].values()):
                return {"ok": False, "error": "he already has exactly this draft"}
            data["seq"] += 1
            ref = f"B{data['seq']}"
            data["drafts"][ref] = {"title": title, "status": "waiting", "versions": [], "created": time.time()}
        data["drafts"][ref]["sources"] = str(note.get("sources") or "")[:2000]
        version = await _show(data, ref, text)
    log.info("blog draft %s version %s sent to Sanjar: %s", ref, version, title)
    return {"ok": True, "blog": f"Draft {ref} version {version} was sent to Sanjar. It is posted only if he approves it."}


def listing() -> str:
    """Every draft with its state, newest first; the full text of the ones he hasn't answered."""
    rows = []
    for ref, d in reversed(load()["drafts"].items()):
        line = f"{ref} (version {len(d['versions'])}) {d['status']}: {d['title']}"
        if d.get("post_id"):
            line += f" https://t.me/{CHANNEL}/{d['post_id']}"
        if d["status"] in OPEN and d["versions"]:
            line += f"\n--- text ---\n{d['versions'][-1]['text']}\n--- end ---"
        rows.append(line)
    return "\n".join(rows) or "No blog drafts yet."


def status_line() -> str:
    """For get_status: the drafts waiting for his answer, and those whose posting was cut off."""
    try:
        drafts = load()["drafts"]
    except (ValueError, KeyError) as e:
        return f"The blog's state file {FILE.name} can't be read ({type(e).__name__}): drafts and posting stand still."

    def named(status: str) -> str:
        return ", ".join(f"{r} \"{d['title']}\"" for r, d in drafts.items() if d["status"] == status)
    lines = []
    if waiting := named("waiting"):
        lines.append(f"Blog drafts waiting for Sanjar's answer: {waiting}")
    if cut_off := named("publishing"):
        lines.append(f"Blog drafts whose posting was interrupted, check the channel or approve again: {cut_off}")
    return "\n".join(lines)


# --- nothing else posts there ---------------------------------------------------------------------

def _names_channel(to: int | str) -> bool:
    """Whether `to` is the channel's @name, t.me link or number, read the way Telethon reads a recipient."""
    to = str(to).strip()
    if to.lstrip("-").isdigit():
        return int(to.lstrip("-")) in (CHANNEL_ID, int(f"100{CHANNEL_ID}"))
    return utils.parse_username(to) == (CHANNEL, False)


async def aimed_at_channel(tg, note: dict) -> bool:
    """Whether an outbox note would be sent to the channel; the outbox refuses it, since nobody approved its text."""
    to = note.get("to")
    if any(r and _names_channel(r) for r in (to, note.get("text_to"), (note.get("announce") or {}).get("chat"))):
        return True
    if isinstance(to, str) and to and not to.lstrip("-").isdigit():
        name, invite = utils.parse_username(to)
        if invite or not name:          # Telethon also takes an invite link or a chat's exact title: ask whose it is
            return _names_channel(await tg.get_peer_id(to))
    return False


# --- his answer ----------------------------------------------------------------------------------

async def _posted(text: str) -> int:
    """The id of the channel post with exactly this text, 0 if there is none."""
    async for m in _tg.iter_messages(CHANNEL, limit=50):
        if (m.raw_text or "").strip() == text:
            return m.id
    return 0


async def approve(ref: str, version: int) -> str:
    """Post the version he saw, word for word, once. The channel itself is read first, so a send whose answer got lost
    (a restart, a dropped connection) is never repeated."""
    if not origin.turn_by_sanjar():
        return ("NOT POSTED: only an OK Sanjar just wrote himself can post, and this turn (or another one running right "
                "now) was not started by him. If he did just say it, call this again in a moment.")
    async with _lock:
        data = load()
        ref, d = _find(data, ref)
        if not d:
            return f"NOT POSTED: no draft {ref}."
        if d["status"] == "published":
            return f"Already posted: https://t.me/{CHANNEL}/{d['post_id']}. Nothing was posted again."
        if d["status"] not in OPEN:
            return f"NOT POSTED: draft {ref} was skipped."
        if version != len(d["versions"]):
            return (f"NOT POSTED: the newest text he has is version {len(d['versions'])}, not {version}. "
                    "Ask him whether he means that one.")
        text, before = d["versions"][-1]["text"], "changing" if d["status"] == "changing" else "waiting"
        try:
            post_id = await _posted(text)
        except Exception as e:
            log.exception("reading the channel before posting %s failed", ref)
            return f"NOT POSTED: couldn't read the channel first ({type(e).__name__}). Try again in a minute."
        if not post_id:
            d["status"] = "publishing"
            _save(data)
            try:
                post_id = (await _tg.send_message(CHANNEL, text, parse_mode=None, link_preview=False)).id
            except Exception as e:
                log.exception("posting %s failed", ref)
                try:
                    post_id = await _posted(text)
                except Exception:
                    return f"UNCLEAR: sending {ref} broke ({type(e).__name__}); look at the channel before trying again."
                if not post_id:
                    d["status"] = before
                    _save(data)
                    return f"NOT POSTED: Telegram refused it ({type(e).__name__}: {str(e)[:150]})."
        d.update(status="published", post_id=post_id, published=time.time())
        _save(data)
    log.info("blog draft %s version %s posted as %s/%s", ref, version, CHANNEL, post_id)
    return f"Posted exactly the text he approved: https://t.me/{CHANNEL}/{post_id}"


async def change(ref: str, changes: str, text: str = "") -> str:
    """He wants it different. text = the whole new post, shown to him at once; else a worker writes the new version."""
    async with _lock:
        data = load()
        ref, d = _find(data, ref)
        if not d:
            return f"No draft {ref}."
        if d["status"] not in ("waiting", "changing"):
            return f"Nothing changed: draft {ref} is {d['status']}."
        if text := text.strip():
            if len(text) > MAX_LEN:
                return f"Not shown: {len(text)} characters, the limit is {MAX_LEN}."
            if bad := private_bits(text):
                return f"Not shown: it contains {bad}."
            version = await _show(data, ref, text)
            return f"He now has version {version} of {ref} in Telegram. Not posted: it needs his OK on that version."
        t = localboard.get(d.get("ticket") or "") if d["status"] == "changing" else None
        if t and t.jarvis in ("Queued", "Working", "Needs me"):
            return f"Ticket {t.ref} is already writing the new version of {ref}: give it this too with add_to_ticket."
        t = _file(f"Blog draft {ref}: version {len(d['versions']) + 1}", change_text(ref, d, changes))
        d.update(status="changing", ticket=t.ref)
        _save(data)
    return f"Ticket {t.ref} writes the new version of {ref}; he gets it in Telegram when it's ready. Nothing was posted."


async def skip(ref: str) -> str:
    async with _lock:
        data = load()
        ref, d = _find(data, ref)
        if not d:
            return f"No draft {ref}."
        if d["status"] not in ("waiting", "changing"):
            return f"Nothing changed: draft {ref} is {d['status']}."
        d["status"] = "skipped"
        _save(data)
    return f"Skipped {ref}. Nothing was posted."


# --- the writing tickets ---------------------------------------------------------------------------

def _hand_in(ref: str = "") -> str:
    again = f" --ref {ref}" if ref else ""
    return f"""Hand it in with (this is the only way, and it is allowed: it is not messaging Sanjar yourself):
`{HERE}/.venv/bin/python {HERE}/scripts/blog.py draft{again} --title "<topic in English>" --text-file <file> --sources "<files, tickets, reports or documentation behind each fact>"`
It sends him the text in his chat with Jarvis and never posts to the channel. If it refuses, fix what it names and run it again.

Done when: the command answered that the draft was sent to Sanjar. He already has the text then, so the final message is one
line for the lead: which draft was sent. Never post to the channel or ask Sanjar anything."""


def new_text(slot: str) -> str:
    return f"""Write one post for Sanjar's Telegram blog @{CHANNEL} for the slot of {slot} and hand it in as a draft.

The channel teaches people {DIRECTION}; Sanjar chose this, and every post must serve it. The post must be useful to its readers: a problem many of them already have in their own work with AI agents, what to do about it, and steps they can apply. It is not a story about what happened to us; our own experience is one or two sentences of proof.

1. Read STYLE.md in the Blog project folder: it holds the direction, topics, shape, language, length, tone and what may never be in a post.
2. `{HERE}/.venv/bin/python {HERE}/scripts/blog.py list` shows the earlier drafts. Choose a reader's problem they don't cover, one that makes an agent's work unreliable and that our real work taught us how to solve.
3. Find the answer and the proof in that work: finished tickets on the Jarvis, Crash Reconstruction and other allowed boards (scripts/board.py list "<project>" --all), git history, reports. Check every fact and number in the source itself, and every command or setting you advise by running it or in its official documentation.
4. Write the post in Uzbek, then do the "Before handing in" check of STYLE.md.

{_hand_in()}"""


def change_text(ref: str, d: dict, changes: str) -> str:
    return f"""Sanjar read draft {ref} of his Telegram blog and wants it changed. Write the new version.

What he wants changed: {changes.strip()}

The channel teaches people {DIRECTION}; the new version must serve that. Keep everything else he didn't mention, except where it breaks STYLE.md in the Blog project folder, which holds the rules for posts: the post must be useful to its readers (their problem, what to do, steps they can apply), with our own experience only as one or two sentences of proof. If the text below is a story, rebuild it that way. A fact you add must be checked in its source.

The text he has now (title: {d['title']}; sources: {d.get('sources') or 'not noted'}):
---
{d['versions'][-1]['text']}
---

{_hand_in(ref)}"""


def _file(title: str, body: str):
    try:
        who = employees.resolve(WRITER)
    except ValueError:
        who = ""                        # no such employee any more: the board picks one
    return localboard.add_ticket(PROJECT, title, body, note="added by the blog", employee=who)


# --- the schedule ------------------------------------------------------------------------------------

def latest_slot(now: datetime) -> str:
    """The date of the last slot that has begun."""
    now = now.astimezone(TZ)
    for back in range(8):
        day = now - timedelta(days=back)
        if day.weekday() in SLOTS and day.replace(hour=SLOT_HOUR, minute=0, second=0, microsecond=0) <= now:
            return day.strftime("%Y-%m-%d")
    raise AssertionError("SLOTS is empty")


async def tick(now: datetime | None = None) -> str:
    """File the writing ticket of a slot that began since the last one. A slot missed while Jarvis was down is made up
    once. Returns the new ticket's ref, or ""."""
    reload_projects()
    if PROJECT not in PROJECTS:
        return ""
    slot = latest_slot(now or datetime.now(TZ))
    async with _lock:
        data = load()
        if data["last_slot"] >= slot:
            return ""
        first = not data["last_slot"]
        ref = ""
        if not first and not project_stopped(PROJECT):          # a brand-new schedule starts with the next slot
            waiting = [r for r, d in data["drafts"].items() if d["status"] == "waiting"]
            title = f"Blog post draft for {slot}"
            if len(waiting) >= MAX_WAITING:
                await _tg.send_message(_owner, f"📝 Blog drafts {' and '.join(waiting)} still wait for your answer (ok / what "
                                       "to change / skip), so I haven't written another one.", parse_mode=None)
            elif not any(t.title == title for t in localboard.tickets(PROJECT)):     # filed, but the note of it was lost
                ref = _file(title, new_text(slot)).ref
                log.info("blog: ticket %s writes the draft for %s", ref, slot)
        data["last_slot"] = slot
        _save(data)
    return ref


def setup(tg, owner_id: int, told=None) -> None:
    global _tg, _owner, _told
    _tg, _owner = tg, owner_id
    if told:
        _told = told


async def run_forever(every: int = 60) -> None:
    while True:
        try:
            await tick()
        except Exception:
            log.exception("the blog schedule failed; trying again in a minute")
        await asyncio.sleep(every)
