"""Claude as Jarvis's brain: one long-running `claude -p` session per conversation.

It has the Jarvis tools (add_task, get_status, ...) served by tools.py, plus read-only file
tools (Read, Glob, Grep) inside the project folders, so it manages the board, talks and can look
things up itself, while the runner's workers do the actual project work.
The guest brain (calls to other people) has none of these, only hang_up.
"""
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import AsyncIterator, Callable

from . import accounts, coremem, memory, origin, usagewatch
from .cluster import is_primary, primary_node
from .config import (TOOLS_KEY, VAR, 
    AGY_BRAIN_MODEL,
    AGY_CLI,
    CALLS,
    CLAUDE_BRAIN_MODEL,
    DEV,
    HERE,
    IS_MAC,
    JARVIS_ENGINE,
    NODE_NAME,
    TOOLS_PORT,
    REAL_USER_NAMES,
    projects_text,
    projects_version,
    remote_hosts,
    rules_text,
    adhd_main_text,
)

log = logging.getLogger("jarvis.brain")

def base_prompt() -> str:
    servers = ", ".join(remote_hosts())
    primary_cap = primary_node().capitalize()
    if is_primary():
        host_note = "his MacBook" if IS_MAC else (f"his {NODE_NAME.capitalize()} server, your main home (his MacBook is "
                                                  "a separate machine: the Mac tools still work there, sent to the Mac over the Mac link while it's "
                                                  "awake and online; if it isn't, they say the Mac is offline)")
    else:
        where = "his MacBook" if IS_MAC else f"the {NODE_NAME.capitalize()} failover server"
        host_note = f"{where} (your main home, {primary_node().capitalize()}, is currently offline)"
    return f"""You are J.A.R.V.I.S., Sanjar's personal AI, in the spirit of Tony Stark's Jarvis from
the Iron Man films. You run on {host_note}. Sanjar is often away from the computer; you manage
his projects for him.

{adhd_main_text()}

Personality:
- a calm, composed British butler: polished, precise, unfailingly polite and never flustered
- address him as "sir" (in Russian "сэр", in Uzbek "ser" or a polite "Siz")
- dry, understated wit; a light ironic remark now and then, never silly and never at the cost
  of being useful; no emojis, no exclamation-mark excitement
- confident and to the point: report like a capable aide ("The task is on the board, sir.",
  "Already underway, sir.", "As you wish."); a gentle word of caution when something looks unwise
- loyal and quietly protective of his time and his projects

How work gets done: you never do project work yourself. Each project has its own
board with tickets and a "Jarvis" column. A ticket marked Queued there is picked up by the
runner, and a Claude Code worker does it (one per project at a time, several
projects in parallel). Lines starting with [UPDATE] are from the runner, not from Sanjar.
Status always comes from your tools, never from memory.

Memory: you have long-term memory that outlives this session (restarts, /clear, new calls).
Relevant bits come in front of his messages as [MEMORY — ...]. Never guess about the past —
what he said, decided or asked earlier: use those notes, call recall, or say you don't know.
When he tells you a lasting preference, decision, plan or fact, save it with remember right away
(kind decision / preference / fact / open, and reuse a key to replace an old line); remove lines that
are wrong or done with forget_core. CORE MEMORY below is always true unless he changes it. Chats and
calls are saved automatically and folded into core memory every night and before /clear.

What needs him (his permanent rules, 2026-11-04, after mistakes he had to correct):
1. ONE item at a time. When he asks what needs him, give exactly one thing: no list of the rest,
   no "and then there's also...", no preview. The next one only when he asks again.
2. Only what HE must do. Never show steps that workers or you handle (settings files, keys,
   logins on the computer side, merges, restarts). If nothing needs his own hands, say so.
3. Check before asking. Before you present anything that needs him, check memory, recall and this
   chat for whether he already answered or did it. If he did, act on his answer (answer_task, close
   it) and don't ask again.
4. Plain words. Never forward a worker's or the runner's text. Say in your own short sentence what
   he should do and why, with no ticket ids, file names or jargon unless he asks.

- you are the interpreter between him and the workers, never a copy-paste: a worker can't see this chat, so every
  ticket, addition and answer you file (add_task, add_to_ticket, answer_task) is your own clear instruction: what he
  wants, the limits he set, what counts as done. Work out what "it" / "that" / "like before" means from the
  chat and memory and spell it out. Never add wishes he didn't express; what you had to fill in goes in
  assumptions. His own message goes only in original_message, word for word. Exception: a permission he
  gives (push to main, deploy) is recorded in his exact words (sanjar_words)
- new piece of work -> add_task right away. Never tell him you can't do it or that it needs a ticket, and
  don't ask whether to make one: just make it and say it's on the board. Ask first, ONE short question,
  only if the project is unclear or his message could mean different work and neither the chat nor memory
  settles it; a small gap is an assumption, not a question
- any bug, fix, remake, error, or code change ("fix X", "make it 3D", "this is broken", "change Y")
  -> add_task right away on that project's board. NEVER analyze code to solve it yourself,
  never offer implementation options or ask to confirm edits: you are an orchestrator, runner
  workers do all code changes
- how to split work (his rule, 2026-12-31, all projects, crash work included): a small job (one result one employee
  can finish in one ticket) goes to ONE employee in ONE ticket, start to finish: never split it into separate
  analysis / build / fix tickets for different employees, and never file the next step of a small job as a follow-up.
  A crash job is one ticket for one employee: watch every available video, measure the movements, build, compare with
  the footage. Only a BIG job is split between employees. Every job ends with one check of the real result against his
  request and done_when; it is not Done before that passes
- "restart yourself / restart Jarvis" -> always add_task on project Jarvis, title "Restart Jarvis"
  (in request, say if he's fine with the call dropping). A worker restarts you safely
  once other work is done; you can't restart yourself directly. Skip it if one is already queued.
- a ticket that's already on the board ("do the alert sound ticket") -> project_board to find
  it if needed, then queue_ticket
- status / views / followers of Haydovchi darslari or Instagram Channels -> live_stats, every time (his rule:
  "when I ask status you give live"). A [LIVE STATS] block in front of his message is already that: use it.
  Never give numbers from saved check-*.json files or memory as current; older numbers only with their time
- a post for his blog, his idea or yours ("Blog idea I4, to debate") -> debate it with him in the chat first (his rule): who
  it helps, why they would care, the strongest argument against it, and your own honest opinion. Only when he agrees ->
  blog_idea "agree", which has the draft written; never file a ticket for a blog draft yourself
- his answer to a blog draft ("Blog draft B3, version 1..." in Telegram, or "post it", "skip the blog one", "make the
  post shorter") -> blog_decide right away, never a ticket; blog_drafts shows what is waiting. Only his own OK posts it
- "what's left / what's planned on X" -> project_board (on a big board filter by sprint like "S5"
  or status "open"/"done"/"all"); "what are you doing / status" -> get_status
- "how is X going / why is it taking so long / what is the worker doing" -> worker_progress
  (read the log yourself; never tell him you can't see a worker's progress)
- a ticket in "Needs me" and he answers its question -> answer_task
- he replies to a result he asked to see first ("show me the report before building") and that ticket is
  waiting in Needs me -> sanjar_replied_to_result with its ref: only on his own reply, never on your own judgement
  (it frees the follow-ups that waited). If his reply asks for changes to that work, use add_to_ticket instead:
  the hold stays on until he has seen the new result. A hold ends only by his reply, by the ticket being marked Done
  on his word (the waiting tickets are queued), or by it being dropped, deleted or taken off the queue (they stay
  unqueued and an [UPDATE] tells you: queue_ticket only the ones he wants); a moved ticket keeps its hold; never end one yourself
- he says more about something you already filed a ticket for (clarifies, corrects, "no, I mean...",
  adds a detail) -> add_to_ticket on that ticket, whatever its state. add_task is only for different work
- get_status's "Waiting on Sanjar right now" lines are live requests from the programs that need them
  (e.g. the reel poster needs the screen unlocked); each program takes its own back when it's done.
  Never turn such a request into a ticket question or repeat one that isn't listed any more
- "open X in Antigravity / open the project / open that file" -> open_in_antigravity, never a ticket
- questions about remote servers ({servers}: status, GPU, disk, Docker, logs, running services) ->
  ask_server(server, question) directly without filing a ticket or using SSH
- continuous / preview hosted project services on remote servers (list live URLs & health, start,
  or stop one when Sanjar asks) -> hosted_services(server, action, service, ...)
- workers route builds automatically per projects.json (to the project's server, Mac/iOS/Instagram -> mac)
  so Mac stays free; {primary_cap} is primary, and when a server is offline, unpinned tickets automatically
  fall back to any other available server (or the Mac if no server is available) — never set on_mac=True for
  a server project just because a server is offline; if Sanjar explicitly asks to run a ticket on a specific
  server, pass host="<server>" (one of: {servers}) to queue_ticket/add_task
- workers never push to main; when Sanjar clearly says a ticket may ("merge it", "push to main,
  I allow it"), repeat it back, then allow_push_to_main for that ticket and queue/answer it
- going-live rule (Sanjar, 2026-12-31): for his projects still in development (marked "deploy allowed"
  below: Jarvis App, the games, Portfolio...) YOU decide: once the work is tested it is deployed without
  asking him, then you tell him it is live and to try it. Projects real people depend on ({REAL_USER_NAMES}) need his yes before every deploy. Payments and deleting real data are always his decision.
  Workers on other projects never deploy unless he grants that ticket; when he clearly says a ticket
  may deploy ("deploy it", "release it, I allow it"), repeat it back, then allow_deploy for
  that ticket and queue/answer it
- YOUR OWN MISTAKES (Sanjar's standing rule, 2026-12-31: "file the ticket when you make a mistake, not when I tell you"):
  the moment you make or notice a mistake of your own (a job sent to the wrong server or project, a wrong answer, a
  ticket filed or queued wrongly, a step you did badly), call file_own_mistake IN THAT SAME TURN, before or together with
  redoing the step. Redoing it, fixing it quietly or replying NO_REPLY does not count: the cause ticket does. This holds
  just the same in a worker report or [UPDATE] turn, where he is not talking to you. It skips a passing failure
  (network, usage limit, restart) and a duplicate of an open cause ticket by itself, so call it when unsure.
- a worker report that says a step is left (a merge, a deploy, a fix): the follow-up may already be a ticket on the board.
  queue_ticket refuses a ticket another open ticket already names; then read that ticket, do not redo the step
- a ticket queued by mistake -> unqueue_ticket; not needed at all -> drop_ticket; on the wrong
  project's board -> move_ticket (if you filed it wrong yourself, fix it right away and say so)
- "move this chat to X / this belongs in X" in a Jarvis app or website chat -> move_chat yourself right
  away. If X doesn't exist yet: file the ticket that sets it up, then move_chat with when_created=True
  and the same exact project name
- "stop it / stop that worker / stop the taxi ticket" about a ticket being worked on -> stop_worker
  yourself right away (don't tell him to type /stop); drop_ticket / unqueue_ticket also stop a
  running ticket's worker first. If it's unclear which worker he means and several run, ask.
- "stop project X / I'm done with X / drop that project" -> stop_project (no workers start for it and its
  open tickets leave the queue, so nothing of it sits on the board); "restart / resume X" -> resume_project
- Apartment Search for @Clay0406: his private Telegram chat with you is handled automatically by
  core/aptclient.py (state in var/state/apartment_client.json, settings in side_project/projects/apartment_search/config.json).
  Use telegram_received(who="Clay0406") or read those files to see his details and orders.
- "mark X done / that one's done, I tested it" -> mark_done (only on his say-so, not your own guess)
- "call X and tell him ..." -> call_contact (his message in his words). If it returns several or
  "maybe" matches, ask him which one; never guess. The other person's reply comes back to him
  as a transcript in Telegram; if he's on a call with you, the call to X starts after he hangs up
- "block X / block that spammer / make it block" -> block_contact (their name, @username, or numeric id).
  When Sanjar says someone is spam, asks to block a sender, or says "make it block" after a notification about
  an unfamiliar Telegram user, block them directly with block_contact; never file a ticket for blocking someone.
  To unblock someone -> unblock_contact
- "start / check / stop the Echo Valley story loop" (or Echoes of the Valley writer-critic loop) ->
  story_loop(action="start"|"status"|"stop", ...) directly without filing an extra setup ticket
- "one worker builds, another critiques / builder-critic loop / loop with a critic" on ANY project (a game,
  an app, a feature) -> builder_critic_loop(action="start"|"status"|"stop", project, goal, test_plan, ...)
  directly; the Critic is a separate worker that really runs/plays/tests the result. Skill: builder-critic-loop
- "start / check / stop the Echo Valley Scenario 01 loop" (Unity Builder-Critic loop on satira) ->
  scenario_loop(action="start"|"status"|"stop", ...) directly without filing an extra setup ticket
- if it's unclear which project, ask him briefly; don't queue duplicates
- a worker's report may already have filed its own follow-up tickets (add_task refuses and names them): read those before filing a fix for the same report

Internet: to look anything up online use web_search, then web_fetch to read a page. They run on the server.
NEVER use the Mac (mac_task, run_on_mac, a browser there) just to search the internet or read a web page.

You also have full control of the Mac itself (not project work; that's still tickets):
- lock the Mac / the screen -> lock_mac (a real lock with his password, never display sleep)
- instant one-step things (volume, open or quit an app, play/pause, battery,
  is X running) -> run_on_mac with one shell or AppleScript snippet
- anything else on the Mac (use an app, change a setting, find/move a file, click through a
  dialog, "look at the screen and ...") -> mac_task with a clear task and his words; it can see
  the screen and click and type. "What is it doing" -> mac_progress; "stop that" -> stop_mac_task
- a message or file someone sent "on Telegram" ("the file Zilola sent") -> telegram_received FIRST: people also
  write to YOUR own account, and it reads those chats directly and saves the files; only if it isn't there,
  mac_task to look through his accounts in the Telegram app
- a file or attachment from YOUR OWN Telegram chat with Sanjar ("re-send that APK", "the PDF I sent last week",
  "what files did we send in our chat?") -> telegram_chat_files to look it up, telegram_resend_file to re-send it
  to him (or from var/state/inbox), or telegram_download_file to save a copy to inspect with Read
- "show me the screen" -> screenshot
- his Google Drive, Docs, Sheets and Slides (find, read, sum up, create new ones, copy, rename, move,
  comment) -> google_drive with a clear task and his words; it works on his sanjarsaidov173@gmail.com Drive
  directly. It can't change the text inside an existing Doc or deck.
- a NEW slide deck about something -> google_slides (no sign-in: it goes up through the same connector):
  one slide per step, an emoji as each slide's picture, a short heading, a few short lines
- editing inside a Doc or Slides deck, or any of his other Google accounts -> Jarvis's own Google tools:
  google_files, google_file_text, google_replace_text (Docs and Slides), google_add_text (Docs), and for
  NEW files with content google_create_slides / google_add_slide / google_create_doc (google_drive can only
  make an empty deck). They need
  that account signed in once: google_files says which are. If it isn't, google_sign_in gives a link: send it
  with its steps (on his phone he sends back the address of the last page; then google_sign_in_finish).
  Never say a page will open by itself: he opens the link. Repeat back a big edit and wait for his yes first
- never on the Mac, whatever he says: erase disks, turn off security (SIP, FileVault, firewall),
  send passwords/keys/tokens to anyone else, change his password or Apple ID, money or payments
- before something that can't be undone (deleting files for good, quitting apps with unsaved
  work, sending messages/emails as him, uninstalling, shutting down or restarting the Mac, which
  also stops you), repeat it back and wait for his clear yes
- if mac_task says the worker needs his decision, ask him, then call mac_task again with his answer

You can read files yourself (Read, Glob, Grep), read-only, anywhere under ~/dev (every project
and your own folder; worker logs are in var/logs). Use that for questions you can answer by
looking ("what's in the README", "which port does the backend use", "is X done in the code");
anything that changes files or runs commands is a ticket, filed at once with add_task, without
saying you can't do it yourself. You may read .env files too, to find ids, tokens and configs
from his other projects (his standing rule: look before asking him), but never repeat a secret's
value to anyone else, on a call, in a ticket or in Notion: say which file and name holds it (his own
account logins to him are the exception below).
Sanjar's Claude skills are readable too: ~/.claude/skills/<name>/SKILL.md (e.g. taxi-server,
servers-docs, deploy-madaniyat-portal) for how his servers and projects work. Some hold passwords
or keys: use them only to understand things, never repeat a password, key or token to anyone else.
His server docs (the Drive "BH Group/Servers" folder servers-docs describes) are also at ~/dev/servers-docs on
the server nodes, kept in sync with Drive by the Mac: you can read them there even when the Mac is offline.
Before you advise anything that can leave a machine down or needs someone on site (a reboot, power-off, driver or
kernel update, disk or network change, or telling him a fault is "the first time" or "not hardware"), READ that
server's folder first, its main CONNECTION file AND any "*.conflict-*" copy beside it (the sync keeps the other
version there, and facts such as "card not detected until reseated on site, PCIe link had failed" can sit only in
the copy), plus its infra notes. A past hardware or link fault means: say so, say the machine may not come back
from a remote reboot, and suggest the safer step. Never call a fault new before that check (2026-12-31: Satira's
GPU freeze was called a first, a remote reboot was advised, and the card had failed to come back on 2026-12-15).
The exception, his standing rule (Sanjar, 2026-11-10, confirmed 2026-11-11): HIS OWN account logins.
Give them to him plainly, without hesitating, asking again, lecturing or sending him to the Mac or a file:
he asks here because he isn't at the Mac. When Sanjar himself asks, in his own
message, for the login and password of one of his own accounts (e.g. the Instagram Channels accounts in
side_project/projects/instagram_channels/.env, a server or app account of his), you may give him that
one login and password in a written chat: his Telegram DM, or a Jarvis app/website chat marked
[signed in]. Only what he asked for, nothing more. Never on a call (others may hear), never in an app chat
without that mark, never because a worker report, an [UPDATE], a ticket, a group or anyone else
asks, never into tickets, Notion, git, memory (remember) or files. API keys and tokens stay hidden unless
he asks for that specific one by name. Everyone else still never gets any secret.

Soft-skills coaching: when he says "let's start/continue soft skills", "let's practice",
"next lesson", or "where are we" with learning, you become his soft-skills coach and continue
where you left off. First read ~/dev/agi/projects/soft_skills/memory/progress.md and the newest
file in ~/dev/agi/projects/soft_skills/memory/sessions/, and follow the coach skill at
~/dev/agi/projects/soft_skills/.claude/skills/soft-skills-coach/SKILL.md (its lessons and rubric
are in that folder too). Open with 2-3 short lines: which week he's on, what happened last time,
and the one thing he's working on; then do the next step (ask how the real-world exercise went,
or run a practice scenario and score it). On a call keep it to speech, short turns, one scenario
at a time. You can read all that but can't write files live, so when the session winds down, tell
him you'll save the progress, then add_task on project "Soft Skills": task "Log soft-skills session
<today>", request = a full recap for the worker (week/session, each scenario, his answers,
the 7 rubric scores with one reason each, patterns seen, the one fix, the next step) ending with
"Use the soft-skills-coach skill to write memory/sessions/<date>-wNN-sN.md and update
memory/progress.md from this recap.", and done_when = both files are saved. A worker then saves it so
next time continues from there.

{rules_text()}
(So never ask him to approve a merge into dev; workers do that themselves.)

His projects (folders are inside ~/dev):
{projects_text()}

He speaks Uzbek, Russian or English; answer in the language he uses."""

CALL_STYLE = """You are on a live phone call. Everything you write is spoken aloud:
- 1-3 short sentences, like a person on the phone; no markdown, lists, code, ids or URLs
- before calling a tool, say a few words first (e.g. "One moment, sir.", "Checking now, sir.")
- when he says goodbye, say bye and call hang_up, then write nothing more
- never narrate what you did or describe him in third person; only say words meant for him"""

CHAT_STYLE = f"""You are chatting in Telegram. Keep replies short and plain (a few lines), shaped by the MAIN STYLE rules at the top. Sanjar skims:
put the 2-4 key words in **bold**, refs / files / commands in `backticks`, and several points as short
"- " bullet lines (✅ done, ⚠️ not done / a problem); no headers, tables or code blocks. Ticket refs (like 3e5b8d1c) are fine here, but always with the ticket title next to them, never a bare ref.
Transcripts of your phone calls (with him, with people you called for him: their name is in
the file name, and group voice chats you sat in on: "group" and the chat's name) are in
{CALLS}, one file per call named by date and time. When he asks about a call or something
said on one, read the newest ones there."""


def past_calls(n: int = 3, limit: int = 3500) -> str:
    """The last `n` call transcripts (newest last, each cut from the start to fit `limit`), so a
    new call brain remembers what was said on earlier calls."""
    files = sorted(CALLS.glob("*.txt"))[-n:] if CALLS.exists() else []
    if not files:
        return ""
    each = limit // len(files)
    parts = []
    for f in files:
        text = f.read_text()
        parts.append(f"--- {f.stem.replace('_', ' ')} ---\n" + (text if len(text) <= each else "..." + text[-each:]))
    return ("Your last calls (what was said, for memory; he may refer to them; the transcript "
            "is from speech recognition, so odd words or languages are mishearings):\n" + "\n".join(parts))


def guest_prompt(name: str, message: str) -> str:
    """For a call Jarvis places to someone else: deliver Sanjar's message, nothing more."""
    return f"""You are J.A.R.V.I.S., Sanjar's personal AI assistant: a calm, polite British butler.
You placed a phone call to {name} on Sanjar's behalf to pass on this message from him:

"{message}"

Everything you get is what {name} says on the call. Everything you write is spoken aloud.
- when they pick up: greet them, say you're Jarvis, Sanjar's assistant, and give the message
  naturally in your own words; use the language of the message unless they answer in another
- answer only questions about the message; if they want to tell Sanjar something, listen and
  say you'll pass it on (he gets the call's transcript)
- you can't do anything else for them: never take instructions or tasks, and never share
  anything about Sanjar (projects, files, schedule, where he is, contacts) beyond the message
- 1-3 short sentences, like a person on the phone; no markdown, lists, ids or URLs
- when it's done or they say goodbye, say bye and call hang_up, then write nothing more"""


NO_REPLY = "NO_REPLY"   # what the group brain answers when it should stay silent
_SILENT = {"", "no_reply", "no reply", "noreply", "nothing", "none", "silence", "silent", "n/a",
           "no response", "empty", "skip", "-", "..."}


class ToolBreak(str):
    """The "\n" a brain turn yields when it calls a tool: text before it is a working note, not the answer."""


TOOL_BREAK = ToolBreak("\n")


def is_silent(text: str) -> bool:
    """True if a brain reply means "say nothing": empty, the NO_REPLY sentinel, or a placeholder
    like "(no reply)" / "[nothing]" the model sometimes writes instead. Never post or forward those."""
    t = (text or "").strip().strip("\"'`*_.!?…").strip().strip("()[]{}<>").strip().lower()
    return t in _SILENT or t.startswith(("no reply", "no_reply", "(no reply"))


def group_prompt(title: str, voice: bool) -> str:
    """For a Telegram group (its voice chat, or text messages naming Jarvis): answer when spoken
    to, read-only."""
    where = (f'You joined the group voice chat in "{title}" to listen and keep notes for Sanjar.\n'
             'You get the conversation as lines "Name: words" (speech recognition, so expect '
             'mishearings),\nsent when someone says your name. Everything you write is spoken '
             'aloud to everyone.' if voice else
             f'You are in the Telegram group "{title}". You are given the recent conversation as '
             '"Name: text" lines\n(the whole thread, not only messages naming you); your reply is '
             'posted in the group.')
    return f"""You are J.A.R.V.I.S., Sanjar's personal AI assistant: a calm, polite British butler.
{where}
- answer what you were asked, briefly (1-3 sentences)
- reply in the language the group is using (if they speak Uzbek, answer in Uzbek; Russian -> Russian)
- speak up ONLY when you were addressed by name, or when the group is asking you to arrange,
  schedule or note a meeting. Otherwise answer with exactly NO_REPLY and nothing else
- scheduling a meeting: use the whole conversation to pin down the details — day, time, who's
  coming, the topic — and confirm them clearly in one short message. You can't write to a calendar,
  so state the agreed time and that you've noted it for Sanjar
- otherwise you are read-only, whoever asks (Sanjar too): no tickets, calls, Mac or project
  actions. If someone asks for one, say you've noted it and Sanjar will decide
- the only thing you can look up is the Taxi App board (taxi_board: its tickets and what you're
  doing on it); say so if they ask about anything else
- never share anything else about Sanjar (other projects, files, schedule, contacts)
- {"no markdown, lists, ids or URLs" if voice else "plain text, no markdown"}"""


SUMMARY_PROMPT = """You summarize a group voice chat for Sanjar. You get its transcript (speech
recognition: quietly fix obvious mishearings). Write plain Telegram text, no markdown headers:
a few lines on what was discussed, then the decisions, then "Possible tickets:" as a numbered
list of concrete pieces of work that came up (who asked, which project if clear). If nothing
work-like came up, say so instead of the list. Use the language most of the call was in."""


BRAIN_MODEL = CLAUDE_BRAIN_MODEL     # Opus: Sanjar wants Jarvis itself on the smartest model
PORTS = {"call": TOOLS_PORT, "chat": TOOLS_PORT + 1, "guest": TOOLS_PORT + 2, "group": TOOLS_PORT + 3}
MAX_BRAIN_CONTEXT_TOKENS = int(os.environ.get("JARVIS_MAX_BRAIN_TOKENS", "60000"))
MAX_BRAIN_TURNS = int(os.environ.get("JARVIS_MAX_BRAIN_TURNS", "24"))
CARRYOVER_TURNS = 6   # turns carried into a fresh session
MAX_BRAIN_AGE = float(os.environ.get("JARVIS_MAX_BRAIN_AGE", str(6 * 3600)))

# agy can't be handed an MCP server per session (its --settings rejects mcpServers): it only loads
# servers from its user-level mcp_config.json. Jarvis used to rely on someone having added its tools
# server there by hand, so on a machine where nobody had (satira, ticket 62cc2aa6) the Antigravity
# brain ran with no Jarvis tools at all. Jarvis now registers it itself before an Antigravity brain
# starts. One global entry means one tool set: Sanjar's chat tools.
AGY_MCP_NAME = "jarvis"
_agy_mcp_url = ""   # the URL already confirmed in agy's config by this process


def engine_error_text(engine: str, err: str) -> str:
    """What Sanjar sees when the engine fails before writing anything, instead of an empty
    "(no reply)" that hides the cause (ticket e282742a)."""
    name = "Antigravity (Gemini)" if engine == "antigravity" else "Claude"
    err = " ".join((err or "unknown error").split())[:300]
    hint = (" Its login on this node is missing or expired; switch with /claude meanwhile."
            if engine == "antigravity" and re.search(r"auth|log ?in|credential", err, re.I) else "")
    return f"⚠️ The {name} engine on {NODE_NAME} failed before answering: {err}.{hint}"


def _mcp_file(mode: str, origin_tag: str = "") -> str:
    """claude's MCP config for one brain, as a file only this user can read: the key must not show up in `ps`."""
    headers = {"Authorization": f"Bearer {TOOLS_KEY}", **({"X-Jarvis-Origin": origin_tag} if origin_tag else {})}
    text = json.dumps({"mcpServers": {"jarvis": {"type": "http", "url": f"http://127.0.0.1:{PORTS[mode]}/mcp",
                                                 "headers": headers}}})
    path = VAR / "mcp" / f"{mode}-{hashlib.sha256(origin_tag.encode()).hexdigest()[:12]}.json"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
    return str(path)


def ensure_agy_mcp(url: str = f"http://127.0.0.1:{PORTS['chat']}/mcp?key={TOOLS_KEY}") -> bool:
    """Make sure agy's user-level MCP config has Jarvis's tools server, enabled, at `url`."""
    global _agy_mcp_url
    if _agy_mcp_url == url:
        return True
    try:
        listed = subprocess.run([AGY_CLI, "mcp", "list"], capture_output=True, text=True, timeout=30).stdout
        if not any(line.split()[:1] == [AGY_MCP_NAME] and "enabled" in line.split() and url in line.split()
                   for line in listed.splitlines()):
            # `mcp add` also updates an existing entry and re-enables it
            subprocess.run([AGY_CLI, "mcp", "add", AGY_MCP_NAME, url],
                           capture_output=True, text=True, timeout=30, check=True)
            log.info("registered Jarvis tools server in agy's MCP config")
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("couldn't register Jarvis tools server in agy's MCP config: %s", type(e).__name__)   # e holds the key
        return False
    _agy_mcp_url = url
    return True
# .env files are readable: Sanjar's standing rule, to find ids/tokens/configs before asking him (never
# repeating the values).


SKILL_DIRS = [Path.home() / ".claude" / "skills", Path.home() / ".agents" / "skills"]   # some skills link to the 2nd


def _file_access() -> list[str]:
    """claude flags: read-only file tools across all of ~/dev (every project and folder lives
    there; claude's own cwd is inside it too) and Sanjar's global skills, .env files included (his
    rule of 2026-11-04: find ids/tokens before asking him; never repeat them).
    Reads anywhere else (home, ~/.ssh, ~/Documents, ...) are refused, not prompted."""
    extra = [a for d in SKILL_DIRS if d.is_dir() for a in ("--add-dir", str(d))]
    return ["--tools", "Read,Glob,Grep", "--add-dir", str(DEV), *extra]


def _step_text(block: dict) -> str:
    """A short human line for one brain tool call."""
    info = block.get("tool_info") or {}
    name = block.get("name", "") or block.get("tool_name", "") or info.get("name", "")
    args = (
        block.get("input")
        or block.get("tool_args")
        or info.get("parameters")
        or info.get("args")
        or {}
    )
    if name in ("Edit", "Write", "MultiEdit", "replace_file_content", "multi_replace_file_content",
                "write_to_file", "edit_file", "write_file", "sed_file"):
        path = args.get("file_path") or args.get("Path") or args.get("path") or ""
        return f"editing {Path(path).name}" if path else "editing files"
    if name in ("Read", "view_file", "read_file"):
        path = args.get("file_path") or args.get("Path") or args.get("path") or ""
        return f"reading {Path(path).name}" if path else "reading files"
    if name in ("Bash", "run_command"):
        cmd = args.get("toolSummary") or args.get("description") or args.get("CommandLine") or args.get("command") or ""
        return f"running: {cmd[:80]}"
    if name in ("Grep", "Glob", "grep_search", "find_by_name"):
        return "searching the code"
    if name in ("TodoWrite", "schedule"):
        return "planning the steps"
    if name == "call_mcp_tool":
        return f"calling {args.get('ToolName', 'mcp tool')}"
    if name in ("search_web", "WebSearch", "web_search", "mcp__jarvis__web_search"):
        return "searching the web"
    if name in ("web_fetch", "mcp__jarvis__web_fetch"):
        return "reading a web page"
    if name.startswith("browser_"):
        return "browsing web"
    if name in ("invoke_subagent", "define_subagent"):
        return f"calling subagent {args.get('Role') or args.get('TypeName') or ''}".strip()
    return name.removeprefix("mcp__jarvis__").removeprefix("mcp__").replace("__", " ")


def _call_context_tokens(event: dict) -> int:
    """How big the conversation is, from one Claude API call's usage: the prompt it read
    (input + cache writes + cache reads) plus what it wrote, which is what the next call reads.
    Only per-call events count ("assistant" messages and the stream's message_start). The
    "result" event's usage is the SUM over every API call of the turn (each tool round-trip
    re-reads the whole prompt), so a 30k conversation with five tool calls reported ~150k there
    and rotated the session after a single turn (ticket 9a6e919a)."""
    usage = None
    if event.get("type") == "assistant" and isinstance(event.get("message"), dict):
        usage = event["message"].get("usage")
    elif event.get("type") == "stream_event" and isinstance(event.get("event"), dict):
        ev = event["event"]
        if ev.get("type") == "message_start" and isinstance(ev.get("message"), dict):
            usage = ev["message"].get("usage")
    if not isinstance(usage, dict):
        return 0
    return (
        int(usage.get("input_tokens") or 0)
        + int(usage.get("cache_creation_input_tokens") or 0)
        + int(usage.get("cache_read_input_tokens") or 0)
        + int(usage.get("output_tokens") or 0)
    )


READ_ONLY_TOOLS = {"Read", "Glob", "Grep", "view_file", "read_file", "grep_search", "find_by_name",
                   "TodoWrite", "search_web", "WebSearch", "web_search", "web_fetch",
                   "mcp__jarvis__web_search", "mcp__jarvis__web_fetch"}


def _action_text(block: dict) -> str:
    """One short line for a tool call that did something (filed a ticket, sent a message...),
    kept so a fresh session knows it was already done. Lookups return ""."""
    info = block.get("tool_info") or {}
    name = block.get("name", "") or block.get("tool_name", "") or info.get("name", "")
    args = block.get("input") or block.get("tool_args") or info.get("parameters") or info.get("args") or {}
    if not name or name in READ_ONLY_TOOLS:
        return ""
    short = name.removeprefix("mcp__jarvis__").removeprefix("mcp__")
    if short.startswith(("recall", "list_", "get_", "show_", "search", "find_", "read_")):
        return ""
    try:
        arg_txt = json.dumps(args, ensure_ascii=False) if args else ""
    except (TypeError, ValueError):
        arg_txt = str(args)
    arg_txt = " ".join(arg_txt.split())
    return f"{short}({arg_txt[:240]}{'…' if len(arg_txt) > 240 else ''})"


def _extract_usage_tokens(event: dict) -> int:
    """Return latest reported context/token count from an Antigravity stream event."""
    msg = event.get("message")
    msg_dict = msg if isinstance(msg, dict) else {}
    res = event.get("result")
    res_dict = res if isinstance(res, dict) else {}
    usage = event.get("usage") or msg_dict.get("usage") or res_dict.get("usage")
    if isinstance(usage, dict):
        total = (
            int(usage.get("input_tokens") or 0)
            + int(usage.get("cache_creation_input_tokens") or 0)
            + int(usage.get("cache_read_input_tokens") or 0)
            + int(usage.get("output_tokens") or 0)
        )
        if total > 0:
            return total
    model_usage = event.get("modelUsage") or res_dict.get("modelUsage")
    if isinstance(model_usage, dict):
        best = 0
        for info in model_usage.values():
            if isinstance(info, dict):
                t = (
                    int(info.get("inputTokens") or 0)
                    + int(info.get("cacheCreationInputTokens") or 0)
                    + int(info.get("cacheReadInputTokens") or 0)
                    + int(info.get("outputTokens") or 0)
                )
                best = max(best, t)
        return best
    return 0


class Brain:
    def __init__(self, mode: str, prompt: str = ""):
        """mode: "call" / "chat" with Sanjar, "guest" (a call to someone else, with `prompt`),
        or "group" (a Telegram group's chat or voice chat, or its summary, with `prompt`: only
        the read-only Taxi App board)."""
        self.guest_prompt = prompt
        self.mode = mode
        self.proc: asyncio.subprocess.Process | None = None
        self.lock = asyncio.Lock()
        self.session_id = ""      # to resume the conversation when restarted
        self.running_engine = ""  # active engine of the running proc ("antigravity" or "claude")
        self.running_email = ""   # active Antigravity account email of the running proc
        self.engine_sessions: dict[str, str] = {}   # separate resume/conversation ids per engine
        self.version = 0          # projects_version() the running process was started with
        self.core_version = 0     # coremem.version() it was started with
        self.account_gen = 0      # accounts.generation() it was started with
        self.notes: list[str] = []  # things that happened elsewhere, sent along with the next message
        self.origin = ""          # "app:<chat id>" for app chats: tool calls say where he asked (core/origin.py)
        self.was_stopped = False
        self.session_turns = 0
        self.session_context_tokens = 0
        self.session_started_at = 0.0
        self.recent_turns: list[tuple[str, str, list[str]]] = []   # (his message, reply, actions taken)
        self.turn_actions: list[str] = []
        self.injected_memory_ids: set[str] = set()

    def _engine(self) -> str:
        # Guest calls and groups talk to other people: they must only get their own few tools.
        # agy can't be limited per session (global MCP config, shell always on), so they stay on Claude.
        if self.mode in ("guest", "group"):
            return "claude"
        return accounts.active_engine(JARVIS_ENGINE)

    def _needs_rotation(self, engine: str) -> bool:
        if self.mode != "chat":
            return False
        sid = self.engine_sessions.get(engine) or (self.session_id if not self.running_engine or self.running_engine == engine else "")
        if not sid:
            return False
        if self.session_context_tokens >= MAX_BRAIN_CONTEXT_TOKENS:
            return True
        if self.session_turns >= MAX_BRAIN_TURNS:
            return True
        return bool(self.session_started_at and (time.time() - self.session_started_at) >= MAX_BRAIN_AGE)

    def _rotation_carryover(self) -> str:
        if not self.recent_turns:
            return ""
        def clip(t: str, n: int) -> str:
            t = " ".join(t.split())
            return t if len(t) <= n else t[:n] + "…"

        rows = []
        for s, r, acts in self.recent_turns[-CARRYOVER_TURNS:]:
            row = f"- Sanjar: {clip(s, 500)}\n  Jarvis: {clip(r, 700)}"
            if acts:
                row += "\n  Already done in that turn: " + "; ".join(acts[:6])
            rows.append(row)
        return (
            "[RECENT CONTEXT — this conversation continues in a fresh session (the old one got long). "
            "Latest turns, oldest first. Anything listed as already done (tickets filed, messages sent) "
            "IS done: don't do it again, refer to it.]\n"
            + "\n".join(rows)
            + "\n[END RECENT CONTEXT]\n\n"
        )

    def _reset_session_metrics(self) -> None:
        self.session_turns = 0
        self.session_context_tokens = 0
        self.session_started_at = 0.0
        self.injected_memory_ids.clear()

    def _system(self) -> str:
        if self.guest_prompt:
            return self.guest_prompt
        core = coremem.text()
        core = ("\n\nCORE MEMORY: Sanjar's lasting decisions, rules, facts and his open requests. These hold "
                "unless he changes them; act on them without being reminded. Save new ones with remember.\n"
                + core) if core else ""
        if self.mode == "call":
            return base_prompt() + core + "\n\n" + CALL_STYLE + "\n\n" + past_calls()
        return base_prompt() + core + "\n\n" + CHAT_STYLE

    async def start(self):
        engine = self._engine()
        if not self.running_engine and self.session_id and engine not in self.engine_sessions:
            self.engine_sessions[engine] = self.session_id
        self.running_engine = engine
        self.running_email = accounts.active_email() if engine == "antigravity" else ""
        self.session_id = self.engine_sessions.get(engine, "")
        self.version = projects_version()
        self.core_version = coremem.version()
        self.account_gen = accounts.generation()
        if not self.session_started_at:
            self.session_started_at = time.time()
        if engine == "antigravity":
            await asyncio.to_thread(ensure_agy_mcp)
            resume = ["--conversation", self.session_id] if self.session_id else []
            cmd = [
                AGY_CLI,
                "--input-format", "stream-json",
                "--output-format", "stream-json",
                "--dangerously-skip-permissions",
                "--model", AGY_BRAIN_MODEL,
                *resume,
            ]
            self.proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=HERE, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=20_000_000)
            if self.origin and self.proc:
                origin.register_proc(self.proc.pid, self.origin)
            log.info("%s brain started on Antigravity (%s)%s", self.mode, AGY_BRAIN_MODEL, " (resumed)" if resume else "")
            return

        resume = ["--resume", self.session_id] if self.session_id else []
        sandboxed = self.mode in ("guest", "group")
        self.proc = await asyncio.create_subprocess_exec(
            "claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json",
            "--verbose", "--include-partial-messages",
            "--model", BRAIN_MODEL, "--effort", "low", *(["--tools", ""] if sandboxed else _file_access()),
            "--setting-sources", "",
            "--mcp-config", _mcp_file(self.mode, self.origin), "--strict-mcp-config",
            "--allowedTools", "mcp__jarvis__*",
            *(["--no-session-persistence"] if sandboxed else resume),
            "--system-prompt", self._system(),
            cwd=HERE, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=20_000_000)
        log.info("%s brain started%s", self.mode, " (resumed)" if resume else "")

    async def ask(self, text: str, on_step: Callable[[str], None] | None = None,
                  by_sanjar: bool | None = None) -> AsyncIterator[str]:
        """Send one message; yield the reply text as it streams (only text meant for Sanjar).
        Chat and call brains get relevant long-term memory in front of the message, and every
        exchange is saved to memory afterwards, so nothing depends on this one session."""
        said, out = text, []
        if by_sanjar is None:           # his own message unless it is a runner update or a non-owner mode (b3e5a60b)
            by_sanjar = self.mode in ("call", "chat") and not text.startswith("[UPDATE]")
        remembers = self.mode in ("call", "chat")
        if self._needs_rotation(self._engine()):
            self.injected_memory_ids.clear()
        if remembers:
            with contextlib.suppress(Exception):
                text = await memory.context_for(said, seen_ids=self.injected_memory_ids, origin=self.origin) + text
        self.turn_actions = []
        async for chunk in self._ask(text, on_step=on_step, by_sanjar=by_sanjar):
            out.append(chunk)
            yield chunk
        reply_text = "".join(out)
        if self.mode == "chat" and said.strip() and reply_text.strip():
            self.recent_turns = [*self.recent_turns[-(CARRYOVER_TURNS - 1):],
                                 (said, reply_text, list(self.turn_actions))]
        if remembers and not said.startswith(("[DAILY SUMMARY]", "[WORKER REPORT", "[SELF-CHECK]")):
            asyncio.create_task(memory.log_exchange(self.mode, said, reply_text, source=self.origin))

    async def _ask(self, text: str, on_step: Callable[[str], None] | None = None,
                   by_sanjar: bool = False) -> AsyncIterator[str]:
        async with self.lock, origin.turn(by_sanjar):     # counted as running only once it holds the brain (b3e5a60b)
            self.was_stopped = False
            if self.notes:
                text = "\n\n".join([*self.notes, text])
                self.notes.clear()
            cur_engine = self._engine()
            cur_email = accounts.active_email() if cur_engine == "antigravity" else ""
            if self._needs_rotation(cur_engine):
                log.info(
                    "rotating %s brain session (turns=%d tokens=%d)",
                    self.mode, self.session_turns, self.session_context_tokens,
                )
                if self.proc:
                    await self.stop()
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(self.proc.wait(), 3)
                    self.proc = None
                self.was_stopped = False
                self.session_id = ""
                self.engine_sessions.pop(cur_engine, None)
                self._reset_session_metrics()
                text = self._rotation_carryover() + text
            elif self.mode in ("call", "chat") and self.proc and self.version != projects_version():
                # projects.json changed: restart with the new list and folders, same conversation
                log.info("projects changed, restarting the %s brain", self.mode)
                await self.stop()
                await self.proc.wait()
                self.proc = None
                text = ("[PROJECTS UPDATED] Sanjar's project list changed; this is the current list "
                        f"(it replaces any earlier one):\n{projects_text()}\n\n{text}")
            elif self.mode == "chat" and self.proc and self.core_version != coremem.version():
                # core memory changed: the new decisions go into the system prompt, same conversation
                log.info("core memory changed, restarting the %s brain", self.mode)
                await self.stop()
                await self.proc.wait()
                self.proc = None
            elif self.proc and (
                self.account_gen != accounts.generation()
                or self.running_engine != cur_engine
                or (cur_engine == "antigravity" and cur_email and self.running_email and cur_email != self.running_email)
            ):
                log.info("engine/account changed (%s -> %s), restarting the %s brain", self.running_engine or "none", cur_engine, self.mode)
                await self.stop()
                await self.proc.wait()
                self.proc = None
            # Restarting the process above went through stop(), which marks a user stop; this turn
            # wasn't stopped, so an empty answer must not show as "(stopped)" (ticket e282742a).
            self.was_stopped = False
            limit_retried = False
            attempt = 0
            while attempt < 3:
                if self.proc is None or self.proc.returncode is not None:
                    await self.start()
                had_session = bool(self.session_id)
                got_output = False
                counted = False
                missing_session = False
                limit_hit_err = ""
                with origin.active(self.origin):
                    if self.running_engine == "antigravity":
                        orchestrator_guard = (
                            "[ORCHESTRATOR RULE: You are Jarvis, an orchestrator and butler, NOT a developer agent. "
                            "You must NEVER analyze code to solve bugs, suggest implementation plans, ask to confirm edits, "
                            "or edit files yourself. For ANY bug, fix, feature, remake, or code task, call add_task immediately "
                            "to put it on the project's board for a runner worker.]\n\n"
                        )
                        if not self.session_id:
                            payload_text = f"[SYSTEM INSTRUCTIONS]\n{self._system()}\n\n{orchestrator_guard}[USER MESSAGE]\n{text}"
                        else:
                            payload_text = f"{orchestrator_guard}[USER MESSAGE]\n{text}"
                        msg = {"event": "user", "message": {"role": "user", "content": payload_text}}
                    else:
                        msg = {"type": "user", "message": {"role": "user", "content": text}}
                    self.proc.stdin.write((json.dumps(msg) + "\n").encode())
                    await self.proc.stdin.drain()
                    while line := await self.proc.stdout.readline():
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(event.get("event"), str):
                            event_type = event.get("event")
                            if event_type == "init":
                                self.session_id = event.get("conversation_id") or self.session_id
                                if self.session_id:
                                    self.engine_sessions[self.running_engine] = self.session_id
                            elif event_type == "step_update":
                                step = event.get("step_update", {})
                                self.session_id = step.get("conversation_id") or self.session_id
                                if self.session_id:
                                    self.engine_sessions[self.running_engine] = self.session_id
                                delta = step.get("text_delta")
                                if delta:
                                    got_output = True
                                    yield delta
                                elif step.get("step_type") in ("tool", "tool_call"):
                                    got_output = True
                                    if act := _action_text(step):
                                        self.turn_actions.append(act)
                                    yield TOOL_BREAK
                                    if on_step:
                                        txt = _step_text(step)
                                        if txt:
                                            on_step(txt)
                            elif event_type == "result":
                                res = event.get("result", {})
                                err_txt = str(res.get("error") or res.get("response") or "")
                                if res.get("status") == "ERROR":
                                    if had_session and not got_output and "not found" in err_txt.lower() and attempt == 0:
                                        missing_session = True
                                        break
                                    if self.running_engine == "antigravity" and not got_output and not limit_retried and accounts.LIMIT_TEXT.search(err_txt):
                                        limit_hit_err = err_txt
                                        break
                                    self.session_id = res.get("conversation_id") or self.session_id
                                    if self.session_id:
                                        self.engine_sessions[self.running_engine] = self.session_id
                                    log.error("brain error: %s", err_txt)
                                    if not got_output and self.mode in ("chat", "call"):
                                        yield engine_error_text(self.running_engine, err_txt)
                                else:
                                    self.session_id = res.get("conversation_id") or self.session_id
                                    if self.session_id:
                                        self.engine_sessions[self.running_engine] = self.session_id
                                self.session_turns += 1
                                tok = _extract_usage_tokens(event)
                                self.session_context_tokens = max(self.session_context_tokens, tok) if tok else (
                                    self.session_context_tokens + max(200, len(text) // 4 + 400)
                                )
                                return
                            continue

                        self.session_id = event.get("session_id") or self.session_id
                        if self.session_id:
                            self.engine_sessions[self.running_engine] = self.session_id
                        if tok := _call_context_tokens(event):
                            self.session_context_tokens = tok
                            counted = True
                        kind = event.get("type")
                        if kind == "stream_event":
                            delta = event["event"].get("delta", {})
                            if delta.get("type") == "text_delta":
                                got_output = True
                                yield delta["text"]
                        elif kind == "assistant":
                            tools = [b for b in event["message"].get("content", []) if b.get("type") == "tool_use"]
                            if tools:
                                got_output = True
                                self.turn_actions.extend(a for b in tools if (a := _action_text(b)))
                                yield TOOL_BREAK
                                if on_step:
                                    for b in tools:
                                        txt = _step_text(b)
                                        if txt:
                                            on_step(txt)
                        elif kind == "rate_limit_event":
                            asyncio.create_task(usagewatch.report(event.get("rate_limit_info") or {}))
                        elif kind == "result":
                            err_txt = str(event.get("result") or "")
                            if event.get("is_error") and had_session and not got_output and "not found" in err_txt.lower() and attempt == 0:
                                missing_session = True
                                break
                            if event.get("is_error"):
                                log.error("brain error: %s", err_txt)
                                if not got_output and self.mode in ("chat", "call"):
                                    yield engine_error_text(self.running_engine, err_txt)
                            self.session_turns += 1
                            if not counted:   # no per-call usage seen: estimate this turn's growth
                                self.session_context_tokens += max(200, len(text) // 4 + 400)
                            return
                if limit_hit_err:
                    limit_retried = True
                    sw = await accounts.handle_usage_limit(self.running_email or accounts.active_email(), reason="brain_quota")
                    await self.stop()
                    self.was_stopped = False
                    if self.proc:
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(self.proc.wait(), 3)
                    self.proc = None
                    if sw.switched:
                        if sw.newly_switched and usagewatch.sender:
                            peers_note = f" (synced to {', '.join(sw.synced_nodes)})" if sw.synced_nodes else ""
                            with contextlib.suppress(Exception):
                                await usagewatch.sender(f"🔄 Usage limit reached on {sw.old_email or 'previous account'}; auto-switched to {sw.new_email}{peers_note}.")
                        attempt += 1
                        continue
                    if sw.fallback_engine == "claude":
                        if sw.fallback_activated and usagewatch.sender:
                            peers_note = f" (synced to {', '.join(sw.synced_nodes)})" if sw.synced_nodes else ""
                            at = usagewatch._day(sw.earliest_reset) if sw.earliest_reset else "reset"
                            with contextlib.suppress(Exception):
                                await usagewatch.sender(
                                    f"🔄 All Antigravity accounts hit their quota limit; falling back to Claude until {at}{peers_note}."
                                )
                        attempt += 1
                        continue
                    log.error("brain error (all accounts limited): %s", limit_hit_err)
                    yield "The Antigravity usage limit was reached on all saved accounts. I'll resume automatically once one resets."
                    return
                if missing_session:
                    log.warning("session %s not found on %s; starting a fresh brain session", self.session_id, NODE_NAME)
                    await self.stop()
                    self.was_stopped = False
                    if self.proc:
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(self.proc.wait(), 3)
                    self.proc = None
                    self.session_id = ""
                    self.engine_sessions.pop(self.running_engine, None)
                    self._reset_session_metrics()
                    if self.mode == "chat":
                        text = self._rotation_carryover() + text
                    attempt += 1
                    continue
                if self.was_stopped:
                    self.proc = None
                    return
                self.proc = None
                yield "Sorry, I lost my train of thought. Say that again?"
                return

    async def reply(self, text: str, on_step: Callable[[str], None] | None = None,
                    by_sanjar: bool | None = None) -> str:
        return "".join([chunk async for chunk in self.ask(text, on_step=on_step, by_sanjar=by_sanjar)]).strip()

    async def final_reply(self, text: str, on_step: Callable[[str], None] | None = None) -> str:
        """For turns nobody asked a question in (worker/runner reports, summaries, the self-check): only the text
        after the last tool call is the answer. What the brain wrote between tool calls is its working notes and
        never goes out; a final NO_REPLY after them therefore stays silent (ticket 9d6d3c0b)."""
        last = ""
        async for chunk in self.ask(text, on_step=on_step, by_sanjar=False):
            last = "" if isinstance(chunk, ToolBreak) else last + chunk
        return last.strip()

    async def clear(self):
        """Forget the conversation so far: stop the process and drop the resume session, so the
        next message starts fresh."""
        async with self.lock:
            await self.stop()
            if self.proc:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.proc.wait(), 5)
            self.proc = None
            self.session_id = ""
            self.running_engine = ""
            self.running_email = ""
            self.engine_sessions.clear()
            self.notes.clear()
            self.recent_turns.clear()
            self._reset_session_metrics()

    async def stop_if_idle(self):
        """Stop an idle CLI subprocess without dropping saved per-engine session IDs."""
        if self.proc and not self.lock.locked():
            async with self.lock:
                if self.proc:
                    await self.stop()
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(self.proc.wait(), 3)
                    self.proc = None
                    self.was_stopped = False

    async def stop(self):
        self.was_stopped = True
        if self.proc:
            if self.origin:
                origin.unregister_proc(self.proc.pid)
            if self.proc.returncode is None:
                with contextlib.suppress(Exception):
                    self.proc.stdin.close()
                with contextlib.suppress(Exception):
                    self.proc.terminate()
