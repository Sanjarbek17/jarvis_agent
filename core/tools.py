"""Jarvis tools for the Claude brain, served as MCP over local HTTP from inside jarvis.py.

Four servers: the call brain (has hang_up), the Telegram brain, the guest brain for calls
Jarvis places to other people (only hang_up, so the person on the line can't use the others),
and the group brain (Telegram groups: only the read-only Taxi App board status).
The tools hold the Notion token and the Telegram session; Claude only sees results.
"""
import asyncio
import contextlib
import logging
from urllib.parse import parse_qs
import secrets
import shutil
import time
from pathlib import Path
from typing import Awaitable, Callable

import uvicorn
from mcp.server.mcpserver import Context, MCPServer

from . import board, cluster, covered, coremem, employees, grants, localboard, macjobs, maclink, memory, origin, remote, selfmistake, showfirst, tickettext, websearch
from . import runner as runner_mod
from .config import (REAL_USER_NAMES, TOOLS_KEY, DEV, IS_MAC, NODE_NAME, PROJECTS, SHOTS, TOOLS_PORT, project_stopped, reload_projects,
                     set_project_stopped)
from .mac import MacWorker, run_quick

log = logging.getLogger("jarvis.tools")
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
EDITOR = "Antigravity IDE"
GROUP_PROJECT = "Taxi App"   # the one board people in groups may ask about
MAC_WAIT = {"Call": 25, "Telegram": 60}   # seconds mac_task waits for a result, then goes on in the background


def _mac_offline() -> str:
    return f"Mac is currently offline (Jarvis is running on {NODE_NAME})."


async def on_mac(op: str, timeout: float = 60, **args) -> dict | None:
    """Jarvis runs on a server: do a Mac-only job on the Mac through the Mac link (ticket 757ea014).
    None = the Mac isn't linked (asleep, offline): the caller says the Mac is offline."""
    if not await maclink.available():
        return None
    return await maclink.call(op, timeout=timeout, **args)


def _mac_failed(res: dict) -> str:
    return f"The Mac couldn't do it: {res.get('error')}"


class Hooks:
    """Filled in by jarvis.py so tools can reach Telegram and the call."""
    send_photo: Callable[[Path, str], Awaitable[None]]
    send_photos: Callable[[list[Path], str], Awaitable[None]]
    hang_up: Callable[[], Awaitable[None]]
    call_contact: Callable[[str, str], Awaitable[str]]
    worker_progress: Callable[[str, str], str]
    mac: MacWorker
    mac_late: Callable[..., Awaitable[None]]   # result after MAC_WAIT
    guard: object = None                       # core/guard.py's Guard
    expenses: Callable[[], Awaitable[str]] = None   # the Flatmates expense topic, read with Jarvis's own Telegram
    post_expenses: Callable[[], Awaitable[str]] = None   # ...and posted there
    received: Callable[[str, int], Awaitable[str]] = None   # other people's chats with Jarvis's account
    chat_files: Callable[..., Awaitable[str]] = None       # files/attachments in Sanjar & Jarvis's Telegram chat
    resend_file: Callable[..., Awaitable[str]] = None      # re-send a file/attachment from Telegram chat history
    download_chat_file: Callable[..., Awaitable[str]] = None   # download a file from Telegram chat history to inbox
    block_contact: Callable[[str], Awaitable[str]] = None   # block spam / users on Telegram (ticket fb74bc39)
    unblock_contact: Callable[[str], Awaitable[str]] = None # unblock users on Telegram
    send_text: Callable[[str, str], Awaitable[str]] = None  # text from Jarvis's own account (ticket 4261babc)
    runner: "Runner"                                                    # core.runner.Runner


hooks = Hooks()


async def take_screenshot(url: str = "") -> Path:
    path = SHOTS / f"shot_{int(time.time())}.png"
    if url:
        chrome = CHROME if Path(CHROME).exists() else (
            shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
        )
        if not chrome:
            raise RuntimeError("Headless Chrome/Chromium is not installed on this node.")
        cmd = [chrome, "--headless=new", "--hide-scrollbars", "--window-size=1440,900",
               f"--screenshot={path}", url]
    else:
        if not IS_MAC:
            res = await on_mac("screenshot", timeout=60)
            if res is None:
                raise RuntimeError(_mac_offline())
            if not res.get("ok"):
                raise RuntimeError(_mac_failed(res))
            saved = maclink.save_files(res.get("files") or [], SHOTS / f"mac-{int(time.time())}")
            if not saved:
                raise RuntimeError("The Mac sent no screenshot.")
            return saved[0]
        cmd = ["screencapture", "-x", str(path)]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.PIPE)
    _, err = await asyncio.wait_for(proc.communicate(), 60)
    if not path.exists():
        why = err.decode(errors="replace").strip()[-300:] or f"exit code {proc.returncode}"
        if not url and "could not create image" in why.lower():
            why += (" (macOS blocks screen capture for Jarvis: it needs Screen Recording permission in "
                    "System Settings > Privacy & Security for the app that runs it, and the display must be awake)")
        raise RuntimeError(why)
    return path


async def open_in_editor(project: str, path: str = "") -> str:
    """Open a project's folders (or one file/subfolder inside them) in Antigravity on the Mac.
    Only paths inside the project's own folders, so nothing private elsewhere gets opened."""
    reload_projects()
    name = next((n for n in PROJECTS if n.lower() == project.strip().lower()), None)
    if not name:
        return f"Unknown project {project!r}. Known: {', '.join(PROJECTS)}"
    roots = [(DEV / f).resolve() for f in PROJECTS[name].get("folders", []) if (DEV / f).is_dir()]
    if not roots:
        return f"{name} has no folder on the Mac yet (config/projects.json)."
    targets = roots
    if path.strip():
        rel = path.strip().removeprefix("/")
        found = [p for root in roots if (p := (root / rel).resolve()).exists()
                 and (p == root or root in p.parents)]
        if not found:
            return f"No {path!r} inside {name}'s folders ({', '.join(r.name for r in roots)})."
        # a file opens in its project folder's window, so the folder tree is there too
        root = next(r for r in roots if r == found[0] or r in found[0].parents)
        targets = [root, found[0]] if found[0] != root else [root]
    proc = await asyncio.create_subprocess_exec("open", "-a", EDITOR, *map(str, targets),
                                                stderr=asyncio.subprocess.PIPE)
    _, err = await asyncio.wait_for(proc.communicate(), 30)
    if proc.returncode:
        return f"Couldn't open it in {EDITOR}: {err.decode(errors='replace').strip()[:300]}"
    shown = ", ".join(str(t).replace(str(Path.home()), "~") for t in targets)
    return f"Opened in Antigravity on the Mac: {shown}"


async def show_photos(photos: list[Path], label: str, ctx=None) -> str:
    """Images for Sanjar go where he asked (ticket 546d965e): into the app chat if the call came from the
    Jarvis app, else to Telegram. Returns where they went, for the tool's answer."""
    o = origin.from_ctx(ctx)
    if not photos:
        return ""
    if o.get("channel") == "app":
        from . import appserver
        if appserver.add_images(o["chat"], photos, label):
            return "shown in this app chat"
    await hooks.send_photos(photos, label)
    return "sent to Telegram"


async def _board_or_empty(project: str, who: str) -> list:
    """Every ticket on a project's board, or [] (logged) when it can't be read."""
    try:
        return await board.all_tickets(project)
    except Exception as e:
        log.warning("%s: couldn't read the %s board: %r", who, project, e)
        return []


def _followed(o: dict, project: str) -> str:
    """A General app chat about one project moves into it when he files a ticket there (ticket f4f11c38)."""
    if o.get("channel") != "app":
        return ""
    from . import appserver
    moved = appserver.follow_ticket(o["chat"], project)
    return f" This chat is about {moved} now, so it moved under {moved} in the app." if moved else ""


MAC_TASK_LIMIT = 4 * 3600


async def mac_task_remote(task: str, words: str, app_chat: str = "") -> tuple[str, list[Path], bool]:
    """mac_task while a server runs Jarvis: the Mac's own worker does it (same result as hooks.mac.run)."""
    res = await maclink.call("mac_task", timeout=MAC_TASK_LIMIT, task=task, words=words, chat=app_chat)
    if not res.get("ok"):
        return f"Failed: {res.get('error')}", [], False
    photos = maclink.save_files(res.get("files") or [], SHOTS / f"mac-{time.strftime('%Y%m%d%H%M%S')}")
    return str(res.get("text") or ""), photos, bool(res.get("question"))


def make_server(source: str) -> MCPServer:
    server = MCPServer("jarvis")

    if source in ("Call", "Guest"):
        @server.tool()
        async def hang_up() -> str:
            """End the phone call (after saying bye)."""
            asyncio.create_task(hooks.hang_up())
            return "Hanging up"

    if source == "Guest":
        return server

    if source == "Group":
        @server.tool()
        async def taxi_board() -> str:
            """The Taxi App board, read-only: what Jarvis is doing on it, and its open tickets by sprint."""
            return (f"Jarvis's work:\n{await board.status_text(GROUP_PROJECT)}\n\n"
                    f"Board:\n{await board.project_board(GROUP_PROJECT)}")
        return server

    @server.tool()
    async def web_search(query: str) -> str:
        """Search the internet (runs on the server, never on the Mac). Returns titles, links and snippets;
        use web_fetch to read a page. Use this for any "look it up / find online" question instead of mac_task."""
        return await websearch.search(query)

    @server.tool()
    async def web_fetch(url: str) -> str:
        """Download a web page (from web_search results or a link Sanjar gave) and return its text. Runs on the
        server, never on the Mac."""
        return await websearch.fetch(url)

    @server.tool()
    async def remember(fact: str, kind: str = "fact", key: str = "") -> str:
        """Save something to Jarvis's CORE memory, which is in every later chat and call: one clear
        self-contained sentence. kind: "decision" (he decided), "preference" (how he wants things,
        rules for you), "fact", or "open" (something he asked for that isn't done yet). key: a short
        kebab-case name; reuse an existing key from CORE MEMORY to replace that line (when he changes
        his mind, or an open request is now done with new info)."""
        if not fact.strip():
            return "Nothing to remember."
        k = coremem.put(fact, kind, key)
        await memory.add(fact, "fact", "brain")
        return f"Remembered in core memory as {k} ({kind})."

    @server.tool()
    async def forget_core(key: str) -> str:
        """Remove one line from CORE memory by its key: wrong, outdated, or an open request that's done."""
        return "Removed from core memory." if coremem.drop(key) else f"No core memory line {key}."

    @server.tool()
    async def recall(query: str) -> str:
        """Search long-term memory (saved facts, past chats and calls, from every session) for
        anything about `query`. Returns whole linked threads (everything said on that topic, in order),
        not single lines. Use it before answering about the past instead of guessing."""
        return await memory.recall_text(query) or "Nothing in memory about that."

    @server.tool()
    async def forget_memory(item_id: str) -> str:
        """Delete one memory item (by the id shown in recall / memory notes), e.g. a wrong or outdated fact."""
        return "Forgotten." if memory.forget(item_id.strip()) else f"No memory item {item_id}."

    def _staffed(fn):
        fn.__doc__ = fn.__doc__.replace("{STAFF}", employees.describe_staff())   # current staff, from config/employees.json
        return fn

    def _parse_host_arg(host: str, on_mac: bool) -> tuple[bool, str]:
        raw = (host or "").strip()
        if raw:
            return True, board.clean_host(raw)
        if on_mac:
            return True, "mac"
        return False, ""

    async def _park_if_held(t) -> str:
        """A lead turn that Sanjar's own message did not start (worker report, [UPDATE], summary, self-check) may not
        start work while he has a report to see first: park the ticket instead of queueing it (ticket b3e5a60b).
        Returns the held ticket's ref if it was parked, else ''."""
        if origin.turn_by_sanjar() or not showfirst.held_refs():
            return ""
        text = "\n".join(await board.body_lines(t.page_id))
        held = showfirst.gate(t.project, t.title, text)
        if not held or held == t.ref:
            return ""
        showfirst.park(held, t.ref, t.project)
        return held

    @server.tool()
    @_staffed
    async def add_task(project: str, task: str, request: str, done_when: str, limits: str = "", assumptions: str = "",
                       original_message: str = "", on_mac: bool = False, host: str = "", employee: str = "",
                       refile: bool = False, after: str = "", ctx: Context = None) -> str:
        """Put a NEW ticket on the project's own board, queued for Jarvis; a Claude Code
        worker will do it. The worker can't see this chat: you are the interpreter, so write what Sanjar means, never
        paste what he typed. If you can't tell what he means, ask him one short question before filing.
        project: a known project name. task: short title.
        request: the main instruction, in your own clear words: what he wants and why, with what "it", "that" or
        "the same" refers to in this chat spelled out (which screen, file, ticket, earlier decision).
        done_when: what counts as done, something the worker can check. Only what follows from his request.
        limits: the limits HE set (what not to touch, deadline, style); empty if he set none.
        assumptions: anything you filled in that he didn't say; never put such a thing in the other fields and
        never add wishes of your own. Empty if none.
        original_message: his message exactly as he typed or said it (all of them if it took several), kept as a
        small reference at the bottom. Leave passwords, keys and tokens out of every field.
        employee: the ONE employee who does it from start to finish, by job; you are the lead and assign by job. A small job (one
        result one employee can finish in one ticket) is filed as ONE ticket, never split into analysis / build / fix tickets
        for different employees; the same employee does the whole job and ends with one check of the real result against
        Sanjar's request and done_when. A crash job is one ticket for one employee (every video watched, movements measured,
        scene built, compared with the footage). Only a BIG job is split between employees. Staff: {STAFF}.
        Empty = the lead picks by the ticket's words (never an anonymous worker). Boards on the Mac only.
        Leave host empty and on_mac=False normally: projects route
        automatically to their configured server, and when a server is offline,
        unpinned server-project tickets automatically fall back to any other available server
        (or the Mac if no server is available) — never set on_mac=True just because
        a server is offline. Set on_mac=True (or host="mac") ONLY for
        work only the Mac can do (signing key, Xcode, the real Mac, his Chrome logins), or
        host="<server>" (e.g. "madaniyat", "satira", "namangan", "andijon") when Sanjar explicitly asks to pin it to that server.
        refile: True only for a deliberate second ticket on work an open or just-finished ticket already covers
        (the refusal names that ticket; check it first).
        after: the ref of a ticket that must finish first (several: comma-separated). Use it only to order separate
        pieces of a BIG job; never to split a small job.
        For a ticket that already exists on the board, use queue_ticket. If he's saying more
        about a ticket already filed ("no, I mean..."), use add_to_ticket instead."""
        if project not in board.boards():
            return f"Unknown project {project!r}. Known: {', '.join(board.boards())}"
        if why := project_stopped(project):
            return f"{project} is stopped ({why}). If he wants work on it again, resume_project first."
        try:
            _, target_host = _parse_host_arg(host, on_mac)
            emp = employees.resolve(employee)
        except ValueError as e:
            return str(e)
        if emp and not localboard.is_local(project):
            return f"{project}'s board isn't on the Mac, so its tickets can't be assigned to an employee."
        if why := tickettext.problem(request, original_message, done_when):
            return why
        who = emp or employees.pick(task, f"{request}\n{done_when}")
        every = None
        if after.strip() and not localboard.is_local(project):
            return (f"Not filed: {project}'s board isn't on the Mac, so a ticket there can't wait on another one (`after`). "
                    "File it without `after`, or queue it yourself once the other ticket is Done.")
        if not refile:
            if every is None:
                every = await _board_or_empty(project, "add_task")
            if mine := [t for t in employees.follow_ups_of(f"{task}\n{request}\n{original_message}", every)
                           if not board.finished(t)]:
                return ("Not filed: the ticket you name already has automatic follow-up ticket(s) on the board: "
                        + "; ".join(f"{t.ref} \"{t.title[:70]}\"" for t in mine[:4])
                        + ". Read them (board show): if they cover the work, leave them or drop them; to file yours anyway "
                        "(and drop the overlap), call add_task again with refile=true.")
            try:
                known = [t for t in every if board.comparable(t)]
            except Exception as e:
                log.warning("add_task: couldn't read the %s board to look for a duplicate: %r", project, e)
                known = []
            if dup := employees.repeats(task, [t.title for t in known]):
                m = next(t for t in known if t.title == dup)
                return (f"Not filed: it repeats ticket {m.ref} \"{dup[:80]}\" ({'open' if not board.finished(m) else 'finished a few days ago'}). "
                        "Add to that ticket (add_to_ticket) or, if a second one is really needed, call add_task again with refile=true.")
        o = origin.from_ctx(ctx)
        label = origin.label(o, source)
        text = tickettext.new_ticket(request, label, limits, done_when, assumptions, original_message)
        t = await board.add_ticket(project, task, text, label, host=target_host, by_sanjar=origin.turn_by_sanjar(),
                                   after=after.strip(), **({"employee": emp} if emp else {}))
        origin.set(t.ref, o)              # its result goes back where he asked (the app chat or Telegram)
        host_note = (f" for {board.host_label(target_host)}" if target_host else "") + (f" as {emp}" if emp else "")
        waits = showfirst.is_parked(t.ref)
        return (f"Added ticket {t.ref} to the {project} board and "
                + ("filed it WITHOUT queueing: Sanjar has a report to see first, so it starts when he replies" if waits
                   else "queued it") + f"{host_note}: {task}" + _followed(o, project))

    @server.tool()
    async def file_own_mistake(short_title: str, mistake: str, noticed: str = "", already_did: str = "",
                               about_ticket: str = "", ctx: Context = None) -> str:
        """Jarvis's OWN mistake (a wrong server, wrong project, wrong answer, a step you got wrong): call this IN THE
        SAME TURN you notice it, before or together with redoing the step, even when nobody told you and even in a
        worker report or [UPDATE] turn. Sanjar's rule: never wait for him to ask. It files the cause ticket on the
        Jarvis board. It refuses a passing failure (network, usage limit, restart: not your mistake) and a duplicate
        of a cause ticket still open (it then names that ticket: say nothing more about it).
        short_title: the mistake in a few plain words. mistake: what went wrong, concretely. noticed: how it showed.
        already_did: what you did about it so far. about_ticket: the ref of the ticket it happened on, if any."""
        return await selfmistake.file(short_title, mistake, noticed, already_did, about_ticket,
                                      origin.from_ctx(ctx), source)

    @server.tool()
    @_staffed
    async def queue_ticket(project: str, ticket: str, on_mac: bool = False, host: str = "", employee: str = "",
                           ctx: Context = None) -> str:
        """Hand an EXISTING ticket on the project's board to Jarvis (sets its Jarvis column to Queued).
        ticket: words from its title, or its ref. Returns the matches if it's ambiguous.
        Leave host empty and on_mac=False normally (unpinned server tickets automatically fall back to
        any available server, or the Mac if no server is up — never set on_mac=True
        for a server project just because a server is offline). Set host="<server>" / "mac" (or host="project" to clear a
        pin back to the project's default) only when Sanjar explicitly wants a specific machine.
        employee: assign it to an employee by job. Staff: {STAFF}. Empty keeps the current one (a ticket with none
        gets one picked by its words); "none" is not allowed. Boards on the Mac only."""
        if project not in board.boards():
            return f"Unknown project {project!r}. Known: {', '.join(board.boards())}"
        found = await board.find_open(project, ticket)
        if len(found) != 1:
            return (f"{len(found)} open tickets match {ticket!r}" +
                    ("".join(f"\n- {t.ref} {t.title}" for t in found[:10]) if found else ". Try other words."))
        t = found[0]
        if why := project_stopped(project):
            return f"{project} is stopped ({why}). If he wants work on it again, resume_project first."
        try:
            explicit, target_host = _parse_host_arg(host, on_mac)
            emp = employees.resolve(employee) if employee else None
        except ValueError as e:
            return str(e)
        if emp == "":
            return "Every ticket needs an employee: name one, or leave employee empty to keep the current one."
        if emp is None and not getattr(t, "employee", "") and t.jarvis != "Working" and localboard.is_local(project):
            emp = employees.pick(t.title, localboard.details(t.ref)["text"])     # never run anonymous (ticket abd14ccc)
        if emp is not None:
            if not localboard.is_local(project):
                return f"{project}'s board isn't on the Mac, so its tickets can't be assigned to an employee."
            if t.jarvis != "Working":
                localboard.set_fields(t.ref, employee=emp)
        o = origin.from_ctx(ctx)
        if t.jarvis == "Working":
            return f"{t.ref} is already Working: {t.title}"
        if t.jarvis == "Queued":
            if not explicit or target_host == t.host:
                return f"{t.ref} is already Queued: {t.title}"
            if not localboard.is_local(project):
                return f"{project}'s board isn't on the Mac, so its tickets can't be pinned to a machine one by one."
            localboard.set_fields(t.ref, host=target_host)
            where = board.host_label(target_host) if target_host else f"{project}'s default host"
            return f"Updated {t.ref} to run on {where}: {t.title}" + _followed(o, project)
        if explicit:
            if not localboard.is_local(project):
                return f"{project}'s board isn't on the Mac, so its tickets can't be pinned to a machine one by one."
            localboard.set_fields(t.ref, host=target_host)
        if cover := await covered.open_cover(t):
            cover = cover.ref
            return (f"{t.ref} NOT queued: open ticket {cover} already names it (a follow-up for the same work). "
                    f"Check that ticket instead of redoing the step: {t.title}")
        if held := await _park_if_held(t):
            origin.set(t.ref, o)
            return (f"{t.ref} NOT queued: Sanjar asked to see ticket {held}'s result first, so it waits and starts "
                    f"when he replies: {t.title}")
        await board.update(t, jarvis="Queued", note=f"queued from {origin.label(o, source)}")
        origin.set(t.ref, o)
        host_note = (f" for {board.host_label(target_host)}" if target_host
                     else " (back to project default)" if explicit else "")
        return f"Queued {t.ref}{host_note}: {t.title}" + _followed(o, project)

    @server.tool()
    async def add_to_ticket(project: str, ticket: str, request: str, limits: str = "", done_when: str = "",
                            assumptions: str = "", original_message: str = "", ctx: Context = None) -> str:
        """Add what Sanjar says about a ticket that's already filed (a clarification, correction, more
        detail, "no, I mean...") to that ticket instead of filing a second one for the same thing.
        ticket: its ref (e.g. the one add_task gave you) or words from its title.
        request: your clear instruction to the worker, who can't see this chat: what he wants changed or added and
        what it replaces, never his message pasted. limits / done_when: only if this changes them. assumptions: what
        you filled in that he didn't say. original_message: his message exactly as he typed or said it, for
        reference. If you can't tell what he means, ask him one short question first. Works in any state:
        Queued -> the worker reads it when it starts; Working -> the running worker gets it as soon as its
        current turn ends and carries on with it; Needs me / Done / Failed -> it's queued again with it."""
        from . import runner as r
        if project not in board.boards():
            return f"Unknown project {project!r}. Known: {', '.join(board.boards())}"
        found = await board.find_open(project, ticket)
        if not found and (t := await board.find_any(ticket.strip().lower())) and t.project == project:
            found = [t]
        if len(found) != 1:
            return (f"{len(found)} tickets match {ticket!r}" +
                    ("".join(f"\n- {t.ref} {t.title}" for t in found[:10]) if found else ". Try other words or its ref."))
        if why := tickettext.problem(request, original_message):
            return why
        t = found[0]
        o = origin.from_ctx(ctx)
        text = tickettext.follow_up("added", request, origin.label(o, source), limits, done_when, assumptions,
                                    original_message)
        await board.append_log(t.page_id, [text])
        origin.set(t.ref, o)
        if t.ref in hooks.runner.current or t.jarvis == "Working":   # Working: maybe a worker being adopted
            r.add_to_ticket(t.ref, text)
            return f"Added to {t.ref} ({t.title}); its worker is running and gets it when its current turn ends."
        if t.jarvis == "Queued":
            return f"Added to {t.ref} ({t.title}); it's queued and its worker will read it when it starts."
        if t.jarvis in ("Needs me", "Done", "Failed"):
            if why := project_stopped(t.project):
                return f"Added to {t.ref}, but {t.project} is stopped ({why}), so it isn't queued again."
            if cover := await covered.open_cover(t):
                await board.append_log(cover.page_id, [text])      # the covering ticket's worker sees it too
                if cover.ref in hooks.runner.current or cover.jarvis == "Working":
                    r.add_to_ticket(cover.ref, text)
                return (f"Added to {t.ref} ({t.title}) and passed on to open ticket {cover.ref}, which already carries "
                        f"its follow-up (the same work), so {t.ref} isn't queued again.")
            if held := await _park_if_held(t):
                return f"Added to {t.ref} ({t.title}); it isn't queued again until Sanjar replies to ticket {held}."
            await board.update(t, jarvis="Queued", note=f"queued again with Sanjar's addition: {request}"[:1900])
            return f"Added to {t.ref} ({t.title}) and queued it again with his addition" + _followed(o, t.project)
        return (f"Added to {t.ref} ({t.title}). It isn't with Jarvis (Status {t.status or '?'}); "
                "queue_ticket it if he wants it worked on.")

    @server.tool()
    async def move_chat(project: str, when_created: bool = False, ctx: Context = None) -> str:
        """Move the Jarvis app or website chat Sanjar is talking in to another project ("General" too).
        Its messages and this conversation stay. when_created=True: the project doesn't exist yet and
        you have filed the ticket that sets it up; the chat moves by itself once a project with exactly
        this name is on his list."""
        from . import appserver
        o = origin.from_ctx(ctx)
        if o.get("channel") != "app":
            return "Only chats in the Jarvis app or website can be moved, and this isn't one."
        chat = appserver.move_chat(o["chat"], project, when_created)
        if not chat:
            return f"Couldn't move this chat to {project!r}: no such project, or this chat can't be moved."
        if chat.get("move_to"):
            return f"This chat will move to {chat['move_to']} as soon as that project exists."
        return f"Moved this chat to {chat['project']}."

    def asks_line() -> str:
        from . import asks
        lines = asks.status_lines()
        return f"\n\n{lines}" if lines else ""

    @server.tool()
    async def get_status(project: str = "") -> str:
        """Jarvis's work: tickets Queued, Working, Needs me, and finished in the last day. Empty = all projects."""
        text = await board.status_text(project)
        if hooks.runner.wait_reason:          # e.g. a ticket held back because RAM is short
            text += f"\n\nRunner: {hooks.runner.wait_reason}"
        if note := hooks.runner.restart_note():
            text += f"\n\nRunner: {note}"
        from . import accounts, usagewatch
        if line := usagewatch.status_line():
            text += f"\n{line}"
        if acct_line := accounts.status_text():
            text += f"\n{acct_line}"
        from . import blog
        if line := blog.status_line():
            text += f"\n{line}"
        return text + asks_line()

    @server.tool()
    async def switch_account(email: str = "") -> str:
        """Switch the active Antigravity account across Mac and all connected server nodes.
        Leave `email` empty to switch to the best available account in the pool."""
        from . import accounts
        sw = await accounts.switch_to_account(email)
        if not sw.switched:
            known = ", ".join(accounts.list_emails()) or "none"
            return f"Couldn't switch account ({sw.reason}). Saved accounts: {known}."
        peers = accounts.sync_note(sw.synced_nodes)
        return f"Switched Antigravity account from {sw.old_email or 'none'} to {sw.new_email}.{peers}"

    @server.tool()
    async def claude_token_status() -> str:
        """Check whether a shared Claude token is saved on this node, which account it belongs to, when it was
        saved and whether it is in use here. Never reveals the token. Use this BEFORE telling Sanjar a token
        is missing or asking him to redo anything."""
        from datetime import datetime
        from . import accounts
        st = accounts.claude_token_status()
        if not st["saved"]:
            return f"No Claude token is saved on this node ({st['file']} is missing or empty)."
        when = datetime.fromtimestamp(st["saved_at"]).strftime("%Y-%m-%d %H:%M") if st["saved_at"] else "unknown time"
        return (f"A Claude token is saved (ends …{st['last4']}), saved {when}, account: "
                f"{st['email'] or 'email unknown'}{' / ' + st['org'] if st['org'] else ''}; "
                f"{'in use here' if st['in_env'] else 'not yet applied in this process'}.")

    @server.tool()
    async def switch_engine(engine: str = "") -> str:
        """Switch the active AI engine ('claude', 'antigravity'/'gemini', 'auto', or '' to toggle)
        and sync the change across Mac and all connected server nodes."""
        from . import accounts, chatcmd
        res = await accounts.switch_engine(engine)
        if not res.switched:
            return f"Couldn't switch engine ({res.reason})."
        chatcmd._clear_runner_hold()
        peers = accounts.sync_note(res.synced_nodes)
        return f"Switched engine from {res.old_engine} to {res.new_engine}.{peers}"

    @server.tool()
    async def project_board(project: str, sprint: str = "", status: str = "") -> str:
        """A project's board with counts per status and per sprint, then the tickets (with refs).
        Filter when a board is big: sprint = an exact sprint like "S5"; status = "open" (default),
        "done", "all", or a specific status name. Says if the list is truncated."""
        if project not in board.boards():
            return f"No board known for {project!r}."
        return await board.project_board(project, sprint, status)

    async def _editable(ticket_ref: str, stop: str = "") -> board.Ticket | str:
        """The ticket, if it may be changed. stop: a reason to stop its running worker first
        (drop / unqueue); without it a ticket being worked on is left alone."""
        t = await board.find_any(ticket_ref)
        if not t:
            return f"No ticket {ticket_ref}. Use project_board to find its ref."
        if t.jarvis == "Working":
            if t.ref in hooks.runner.current:
                if not stop:
                    return f"{t.ref} ({t.title}) is being worked on right now; stop it first with stop_worker."
                await hooks.runner.stop_and_wait(t.ref, stop, quiet=True)
                t = await board.find_any(ticket_ref) or t
        return t

    @server.tool()
    async def stop_worker(project: str, reason: str = "") -> str:
        """Stop workers running right now (same as Sanjar's /stop command), e.g. when he says "stop it" about
        a ticket in progress. project: a ticket ref stops that ticket's worker; a project name stops ALL of that
        project's workers (several can run at once), so prefer the ref when he means one ticket. Their tickets
        go off the queue; nothing else changes. reason: his words."""
        if not hooks.runner.targets(project):
            busy = ", ".join(f"{c.project} ({ref})" for ref, c in hooks.runner.current.items()) or "none"
            return f"No worker is running for {project!r}. Running now: {busy}."
        cards = await hooks.runner.stop_and_wait(project, reason or "Sanjar asked to stop it", quiet=True)
        if not cards:
            return f"The {project} worker had already finished."
        return ("Stopped " + ", ".join(f"{c.ref} [{c.project}] ({c.title})" for c in cards)
                + "; " + ("that ticket is" if len(cards) == 1 else "those tickets are") + " off the queue.")

    def _project_name(name: str) -> str | None:
        reload_projects()
        return next((p for p in PROJECTS if p.lower() == name.strip().lower()), None)

    @server.tool()
    async def stop_project(project: str, reason: str) -> str:
        """Stop a whole project Sanjar is done with or has paused (e.g. "stop the apartment search"): its
        running workers stop, its open tickets (Queued, Needs me, Failed) leave Jarvis's queue so they don't
        sit on the board, its hosted services and scheduled backup/monitor jobs stop, and no ticket of it
        starts until resume_project. Nothing is deleted. reason: his words."""
        name = _project_name(project)
        if not name:
            return f"Unknown project {project!r}. Known: {', '.join(PROJECTS)}"
        why = f"{time.strftime('%Y-%m-%d')}: {reason or 'Sanjar stopped it'}"
        set_project_stopped(name, why)
        stopped = await hooks.runner.stop_and_wait(name, f"the project is stopped ({why})", quiet=True) if hooks.runner.targets(name) else []
        closed = await runner_mod.close_project_tickets(name, why)
        stopped_svcs = await remote.stop_project_services(name)
        if name == "Apartment Search":
            from . import aptclient
            if aptclient.STATE_FILE.exists():
                aptclient.set_active(False)
            if aptclient.APT_CONFIG.exists():
                await aptclient.update_apt_config({"active": False})
        if IS_MAC:
            disabled_jobs = await asyncio.to_thread(macjobs.disable_project_backup_jobs, name)
        else:
            res = await on_mac("disable_project_jobs", timeout=20, project=name)
            disabled_jobs = list((res or {}).get("disabled") or []) if res and res.get("ok") else []
        refs = [t.ref for t in stopped] + [t.ref for t in closed]
        parts = [f"{name} is stopped."]
        parts.append(f"Took {len(refs)} ticket(s) off the queue: {', '.join(refs)}." if refs else "It had no open tickets.")
        if stopped_svcs:
            parts.append(f"Stopped hosted service(s): {', '.join(stopped_svcs)}.")
        if disabled_jobs:
            parts.append(f"Disabled scheduled job(s): {', '.join(disabled_jobs)}.")
        return " ".join(parts) + " Any external autopilot outside Jarvis/launchd isn't touched by this."

    @server.tool()
    async def resume_project(project: str) -> str:
        """Undo stop_project: tickets of this project can be queued and started again (re-queue the ones
        he wants with queue_ticket; stop_project took them off the queue)."""
        name = _project_name(project)
        if not name:
            return f"Unknown project {project!r}. Known: {', '.join(PROJECTS)}"
        if not project_stopped(name):
            return f"{name} isn't stopped."
        set_project_stopped(name, None)
        if name == "Apartment Search":
            from . import aptclient
            if aptclient.STATE_FILE.exists():
                aptclient.set_active(True)
        return f"{name} is active again; queue the tickets he wants with queue_ticket."

    @server.tool()
    async def unqueue_ticket(ticket_ref: str, reason: str) -> str:
        """Take a ticket off Jarvis's queue (clears its Jarvis column), e.g. queued by mistake.
        It stays on the board as it is; Jarvis just won't work on it."""
        t = await _editable(ticket_ref, stop=f"unqueued: {reason}")
        if isinstance(t, str):
            return t
        await board.unqueue(t, reason)
        return f"{t.ref} is off the queue: {t.title}"

    @server.tool()
    async def drop_ticket(ticket_ref: str, reason: str) -> str:
        """Drop a ticket that isn't needed: off Jarvis's queue and marked Dropped on its board
        (nothing is deleted; Sanjar can undo it on the board)."""
        t = await _editable(ticket_ref, stop=f"dropped: {reason}")
        if isinstance(t, str):
            return t
        how = await board.drop(t, reason)
        return f"Dropped {t.ref} ({how}): {t.title}"

    @server.tool()
    async def mark_done(ticket_ref: str, reason: str = "") -> str:
        """Mark a ticket Done on its board (Jarvis column + the board's Status both set to Done),
        e.g. one Sanjar tested himself and confirmed works. Only on his clear say-so, not your own
        call. reason: his words or why it's done."""
        t = await _editable(ticket_ref)
        if isinstance(t, str):
            return t
        how = await board.mark_done(t, reason or "Sanjar confirmed it works")
        return f"Marked {t.ref} Done ({how}): {t.title}"

    @server.tool()
    async def move_ticket(ticket_ref: str, to_project: str, reason: str) -> str:
        """Move a ticket to another project's board, e.g. filed on the wrong board. The copy keeps
        the title and text and is queued if the original was; the original is marked Dropped."""
        if to_project not in board.boards():
            return f"Unknown project {to_project!r}. Known: {', '.join(board.boards())}"
        t = await _editable(ticket_ref)
        if isinstance(t, str):
            return t
        if t.project == to_project:
            return f"{t.ref} is already on the {to_project} board: {t.title}"
        new = await board.move(t, to_project, reason, by_sanjar=origin.turn_by_sanjar())
        return (f"Moved to {to_project} as {new.ref}" + (" (queued)" if new.jarvis == "Queued" else "")
                + f": {t.title}; the old {t.ref} on {t.project} is marked Dropped.")

    async def _grant_ticket(ticket_ref: str, what: str, label: str, log_verb: str, sanjar_words: str) -> str:
        t = await board.find_any(ticket_ref)
        if not t:
            return f"No ticket {ticket_ref}."
        grants.allow(t.ref, what, sanjar_words)
        await board.append_log(t.page_id, [f"Sanjar allowed {log_verb} for this ticket: {sanjar_words}"])
        return (f"{t.ref} may {label} on its next run ({t.title}). It's {t.jarvis or 'not queued'}"
                + ("; queue it or answer it so a worker runs." if t.jarvis not in ("Queued", "Working") else "."))

    def _revoke_ticket(ticket_ref: str, what: str, label: str) -> str:
        return (f"{ticket_ref}: permission to {label} removed."
                if grants.revoke(ticket_ref.strip().lower(), what)
                else f"{ticket_ref} had no permission to {label}.")

    @server.tool()
    async def allow_push_to_main(ticket_ref: str, sanjar_words: str) -> str:
        """Let ONE ticket's worker push / merge to main (normally forbidden). Only when Sanjar
        himself clearly says so for that ticket, never on your own idea or a worker's request;
        repeat it back first ("push to main for <ticket>, sir?"). sanjar_words: his permission in
        his exact words, copied and never rephrased (it's the proof he agreed).
        Lasts until that ticket is Done (7 days max). Queue or answer the ticket after this."""
        return await _grant_ticket(ticket_ref, grants.PUSH_MAIN, "push to main", "pushing to main", sanjar_words)

    @server.tool()
    async def revoke_push_to_main(ticket_ref: str) -> str:
        """Take back a ticket's permission to push to main."""
        return _revoke_ticket(ticket_ref, grants.PUSH_MAIN, "push to main")

    @server.tool(description=f"""Let ONE ticket's worker deploy to production servers (only needed for projects
        with real users: {REAL_USER_NAMES}; projects in development deploy once tested, no grant). Only when Sanjar
        himself clearly says so for that ticket, never on your own idea or a worker's request; repeat it back first
        ("deploy to production for <ticket>, sir?"). sanjar_words: his permission in his exact words,
        copied and never rephrased (it's the proof he agreed). Lasts until that
        ticket is Done (7 days max). Queue or answer the ticket after this.""")
    async def allow_deploy(ticket_ref: str, sanjar_words: str) -> str:
        return await _grant_ticket(
            ticket_ref, grants.DEPLOY, "deploy to production", "deploying to production", sanjar_words
        )

    @server.tool()
    async def revoke_deploy(ticket_ref: str) -> str:
        """Take back a ticket's permission to deploy to production."""
        return _revoke_ticket(ticket_ref, grants.DEPLOY, "deploy to production")

    @server.tool()
    async def answer_task(ticket_ref: str, answer: str, original_message: str = "", by_jarvis: bool = False,
                          ctx: Context = None) -> str:
        """Give Sanjar's answer to a ticket waiting in "Needs me"; it's queued again and the worker continues.
        answer: his decision as a clear instruction the worker can act on without this chat: what was asked and what
        he decided ("Use the blue logo on both screens", not "the second one"), nothing he didn't say.
        original_message: his answer exactly as he typed or said it, for reference.
        by_jarvis: True when you decided it yourself (his rules, memory, the docs), so it isn't shown as his word.
        If he allows a push to main or a deploy, that needs allow_push_to_main / allow_deploy, not only this."""
        t = await board.find(ticket_ref)
        if not t:
            return f"No ticket {ticket_ref}"
        if why := tickettext.problem(answer, original_message):
            return why
        if by_jarvis and showfirst.is_held(t.ref):
            return (f"Not done: Sanjar asked to see ticket {t.ref}'s result first, so only his own reply can send it on. "
                    "Show him the result and ask.")
        o = origin.from_ctx(ctx)
        who = "Jarvis, on his behalf" if by_jarvis else origin.label(o, source)
        text = tickettext.follow_up("answered", answer, who, original_message=original_message)
        await board.append_log(t.page_id, [text])
        await board.update(t, jarvis="Queued", note=f"{'Jarvis' if by_jarvis else 'Sanjar'}'s answer: {answer}")
        origin.set(t.ref, o)
        freed = [] if by_jarvis else await showfirst.replied(t.ref)
        return (f"{t.ref} is queued again with the answer: {t.title}"
                + (f" Follow-ups queued now: {', '.join(freed)}." if freed else ""))

    @server.tool()
    async def sanjar_replied_to_result(ticket_ref: str) -> str:
        """Call this when Sanjar has answered a result he asked to see first ("show me the report before building"); the ticket waits in Needs me until then.
        Until then no follow-up ticket of it starts and nobody answers for him; this frees them. Only for his own reply."""
        t = await board.find(ticket_ref)
        if not t:
            return f"No ticket {ticket_ref}"
        if not showfirst.is_held(t.ref):
            return f"{t.ref} isn't waiting for his reply."
        freed = await showfirst.replied(t.ref)
        return f"{t.ref} released." + (f" Follow-ups queued now: {', '.join(freed)}." if freed else " No follow-up was waiting.")

    @server.tool()
    async def live_stats(project: str) -> str:
        """Instagram numbers read RIGHT NOW (followers, views of the newest reels) for "Haydovchi darslari" or
        "Instagram Channels", each labelled with the time it was read. Use it for every status / views / followers
        question about them; never answer those from saved check-*.json files or memory (Sanjar, ticket 0960b065).
        Takes up to a minute or two the first time; a reading is reused for 15 min."""
        from . import livestats
        if project not in livestats.PROJECTS:
            return f"No live stats for {project!r}; they exist for: {', '.join(livestats.PROJECTS)}"
        return livestats.text(await livestats.fetch(project))

    @server.tool()
    async def worker_progress(project: str, ticket: str = "") -> str:
        """How a Claude Code worker is doing, read from its live log: running or finished, how long,
        its last steps, the command it's waiting on and that command's latest output (e.g. a slow
        build). ticket: a ref for an older run; empty = the project's current or latest run."""
        return hooks.worker_progress(project, ticket)

    @server.tool()
    async def open_in_antigravity(project: str, path: str = "") -> str:
        """Open a project in Antigravity (Sanjar's editor) on the Mac, right away, no ticket needed.
        path: optional file or subfolder inside the project, e.g. "docs/PLAN.md"; empty = the
        project's folder(s)."""
        if not IS_MAC:
            res = await on_mac("open_editor", project=project, path=path)
            return _mac_offline() if res is None else res.get("text") or _mac_failed(res)
        return await open_in_editor(project, path)

    @server.tool()
    async def screenshot(url: str = "", ctx: Context = None) -> str:
        """Show Sanjar a screenshot (in the chat he's talking in: the Jarvis app or Telegram): of a web
        page if url is given, else of the Mac screen."""
        try:
            path = await take_screenshot(url)
        except Exception as e:
            log.warning("screenshot failed: %s", e)
            return f"Screenshot failed: {e}"
        return "Screenshot " + await show_photos([path], url or "Mac screen", ctx)

    @server.tool()
    async def call_contact(contact: str, message: str) -> str:
        """Phone someone on Telegram and give them a message from Sanjar by voice; Sanjar gets the
        call's transcript afterwards. contact: their name as saved in contacts, or @username.
        message: what to tell them, in Sanjar's words. Returns the matches if it's not clear who."""
        return await hooks.call_contact(contact, message)

    @server.tool()
    async def send_text(contact: str, text: str) -> str:
        """Send a text message on Telegram from YOUR OWN account (Jarvis's), not Sanjar's, to one person, when
        Sanjar asks. contact: their name as saved in contacts, or @username. text: the message, word for word.
        Returns the message id when sent, or the matches if it's not clear who (then ask Sanjar; never guess)."""
        if hooks.send_text is None:
            return "Sending texts is not available right now."
        return await hooks.send_text(contact, text)

    @server.tool()
    async def block_contact(contact: str) -> str:
        """Block a spam sender or user on Telegram so they cannot message or call Jarvis's account anymore.
        contact: name, @username, or numeric user ID (from an unfamiliar sender notification)."""
        if hooks.block_contact is None:
            return "Blocking is not available right now."
        return await hooks.block_contact(contact)

    @server.tool()
    async def unblock_contact(contact: str) -> str:
        """Unblock a previously blocked user on Telegram.
        contact: name, @username, or numeric user ID."""
        if hooks.unblock_contact is None:
            return "Unblocking is not available right now."
        return await hooks.unblock_contact(contact)

    @server.tool()
    async def lock_mac() -> str:
        """Lock the Mac for real: the login window comes up and only Sanjar's password opens it (not display
        sleep, which may not ask for a password). Use this whenever he says lock the Mac / the screen."""
        if not IS_MAC:
            res = await on_mac("lock")
            if res is None:
                return _mac_offline()
            return ("Locked the Mac." if res.get("locked") else "Couldn't lock the Mac.") if res.get("ok") else _mac_failed(res)
        from . import guard
        return "Locked the Mac." if await asyncio.to_thread(guard.lock_screen) else "Couldn't lock the Mac."

    @server.tool()
    async def run_on_mac(script: str, language: str = "shell") -> str:
        """Run ONE quick shell (zsh) or AppleScript snippet on the Mac right now and get its output:
        instant things like volume, open/quit an app, play/pause music, battery,
        what's running. language: "shell" or "applescript". Anything with several steps, the
        screen, or unknown apps -> mac_task. Same safety rules as mac_task."""
        log.info("run_on_mac (%s): %s", language, script[:200])
        if not IS_MAC:
            res = await on_mac("run", timeout=60, script=script, language=language)
            return _mac_offline() if res is None else res.get("text") or _mac_failed(res)
        return await run_quick(script, language)

    @server.tool()
    async def telegram_received(who: str = "", days: int = 7) -> str:
        """What other people sent to YOUR OWN Telegram account (Jarvis's), read straight from Telegram: their
        private chats with you, messages with times, and every file they sent, downloaded to the Mac with its path.
        People do write to you directly (Zilola sent her timer index.html here, ticket 8d867330). When Sanjar asks
        for a message or file someone sent "on Telegram", check here FIRST, before asking the Mac worker.
        who: part of their name or @username ("" = everyone). days: how far back."""
        return await hooks.received(who, days)

    @server.tool()
    async def telegram_chat_files(
        query: str = "",
        days: int = 0,
        sender: str = "",
        kind: str = "",
        limit: int = 20,
    ) -> str:
        """Look up files and attachments (documents, photos, videos, voice notes, audio) previously sent
        in YOUR OWN Telegram chat with Sanjar (either by him or by you). Returns matching items newest
        first with message_id, time, sender, type, filename, size, and caption.
        query: words from the filename or message text/caption ("" = all).
        days: only look back this many days (0 = search recent media history without a day limit).
        sender: "sanjar", "jarvis", or "" (both).
        kind: "document", "photo", "video", "voice", "audio", or "" (any attachment).
        limit: max results (default 20, max 50)."""
        if hooks.chat_files is None:
            return "Telegram chat history isn't connected right now."
        return await hooks.chat_files(query, days, sender, kind, limit)

    @server.tool()
    async def telegram_resend_file(
        message_id: int = 0,
        file_path: str = "",
        caption: str = "",
        target: str = "auto",
        as_document: bool = False,
        ctx: Context = None,
    ) -> str:
        """Re-send a file or attachment to Sanjar from YOUR OWN Telegram chat history (found with
        telegram_chat_files) or from a saved file inside var/state/inbox (e.g. from telegram_received).
        message_id: Telegram message id from telegram_chat_files.
        file_path: path inside var/state/inbox (used only if message_id is 0).
        caption: optional short caption to send with it.
        target: "auto" (this app chat if asked from the Jarvis app/website, else Telegram),
                "telegram" (always re-send to Sanjar's Telegram chat), or "app".
        as_document: True to send a photo/media as a downloadable file document."""
        if hooks.resend_file is None:
            return "Telegram isn't connected right now."
        return await hooks.resend_file(
            message_id=message_id,
            file_path=file_path,
            caption=caption,
            target=target,
            as_document=as_document,
            origin_info=origin.from_ctx(ctx),
        )

    @server.tool()
    async def telegram_download_file(message_id: int) -> str:
        """Download a file/attachment from YOUR OWN Telegram chat with Sanjar (message_id from
        telegram_chat_files) into var/state/inbox/history/ and return its local path so you can
        inspect it with Read."""
        if hooks.download_chat_file is None:
            return "Telegram isn't connected right now."
        return await hooks.download_chat_file(message_id)

    @server.tool()
    async def mac_task(task: str, sanjar_words: str, ctx: Context = None) -> str:
        """Have the Mac worker do something on the Mac itself: use any app, change settings, find or
        move files, fill something in, click and type on the screen. It remembers earlier Mac
        tasks ("now close it"). task: what to do, clearly. sanjar_words: what he actually said.
        Something sent on Telegram: check telegram_received first (your own account, read directly); the Mac
        worker sees the Telegram app only by screen, with Sanjar's accounts and yours in it.
        Waits a little for the result; a longer task finishes in the background and its
        result comes to Sanjar where he asked (the app chat or Telegram), and to you as an [UPDATE]."""
        if not IS_MAC:
            if not await maclink.available():
                return _mac_offline()
            busy = ""
            job = asyncio.create_task(mac_task_remote(task, sanjar_words, origin.from_ctx(ctx).get("chat", "")))
        else:
            busy = hooks.mac.current
            job = asyncio.create_task(hooks.mac.run(task, sanjar_words, origin.from_ctx(ctx).get("chat", "")))
        done, _ = await asyncio.wait({job}, timeout=MAC_WAIT[source])
        if job not in done:
            app_chat = origin.from_ctx(ctx).get("chat", "")
            job.add_done_callback(lambda j: asyncio.create_task(hooks.mac_late(task, *j.result(), app_chat=app_chat)))
            return ("Still working on it" + (f" (after the task before it: {busy})" if busy else "")
                    + "; the result goes to Sanjar when it's done, where he asked.")
        text, photos, question = job.result()
        where = await show_photos(photos[:10], "Mac", ctx)
        return (f"The Mac worker needs Sanjar's decision: {text}" if question else text) + \
               (f" ({len(photos)} screenshot(s) {where})" if photos else "")

    @server.tool()
    async def mac_guard(action: str) -> str:
        """The Mac guard: when Sanjar says "guard" (he's leaving the Mac), arm it; while it's on, anyone
        touching the Mac gets photographed and he's alerted on Telegram. It never turns on by itself.
        action: "on", "off", "status", or "test" (take a camera photo now and send it)."""
        if not IS_MAC:
            res = await on_mac("guard", timeout=90, action=action)
            return _mac_offline() if res is None else res.get("text") or _mac_failed(res)
        if hooks.guard is None:
            return _mac_offline()
        action = action.strip().lower()
        if action == "on":
            return hooks.guard.arm()
        if action == "off":
            return hooks.guard.disarm()
        if action == "test":
            return await hooks.guard.test()
        return hooks.guard.status()

    @server.tool()
    async def google_drive(task: str, sanjar_words: str, share: bool = False) -> str:
        """Read, search, create or edit Sanjar's Google Drive files, Google Docs, Sheets and Slides (his
        sanjarsaidov173@gmail.com Drive) through a helper that has the Drive tools. task: what to do,
        clearly (which file, what to read or change). sanjar_words: what he actually said. share=True
        only if he asked to share a file or change who can see it. Never deletes. Takes ~10-60 s."""
        from . import drive
        log.info("google_drive: %s", task[:200])
        return await drive.run(task, sanjar_words, share)

    @server.tool()
    async def google_slides(title: str, slides: list[dict], subtitle: str = "") -> str:
        """Make a NEW picture-heavy Google Slides deck in his Drive (sanjarsaidov173@gmail.com), no sign-in needed.
        slides: one per step/point, in order: {"icon": "one emoji as the picture", "title": "short heading",
        "short": "1-2 words for the overview", "lines": ["up to 4 short lines"]}. Adds a title slide with every
        icon and a recap slide with the icons joined by arrows. Takes 1-5 minutes; returns the link."""
        from . import drive
        log.info("google_slides: %s (%d slides)", title, len(slides))
        return await drive.upload_slides({"title": title, "subtitle": subtitle, "slides": slides[:12]})

    async def _google(fn, *args) -> str:
        from . import google
        try:
            return await fn(*args)
        except google.GoogleError as e:
            return str(e)
        except Exception as e:
            log.exception("google tool failed")
            return f"Google failed: {e}"

    @server.tool()
    async def google_sign_in(account: str = "") -> str:
        """A link that signs one of Sanjar's Google accounts in for Jarvis's own Google tools (editing inside
        Docs and Slides, any of his accounts). account: its email, to pre-fill. Send him the link and what the
        answer says."""
        from . import google
        try:
            link = google.sign_in_link(account)
        except google.GoogleError as e:
            return str(e)
        return (f"Sign-in link (works for 30 min): {link}\n\nTell him: open it, pick the account, press Allow (if "
                "Google warns the app isn't verified: Advanced, then go on). On the Mac it finishes by itself. On his "
                "phone the last page won't load: he copies that page's address (it starts with http://127.0.0.1:8791) "
                "and sends it to you; then call google_sign_in_finish with it. One account per link.")

    @server.tool()
    async def google_sign_in_finish(address: str) -> str:
        """Finish a Google sign-in with the address of the page Google sent him to (http://127.0.0.1:8791/?code=...)."""
        from . import google
        return await _google(google.finish, address)

    @server.tool()
    async def google_files(account: str = "", search: str = "") -> str:
        """Files in one of his signed-in Google accounts, newest first. account: email (or part); empty if only
        one is signed in. search: words in the name or text. Also lists which accounts are signed in."""
        from . import google

        async def go():
            email = google.which(account)
            files = await google.list_files(email, search)
            rows = [f"- {f['name']} ({google.MIME.get(f['mimeType'], f['mimeType'].split('.')[-1])}, "
                    f"{f['modifiedTime'][:10]}) {f.get('webViewLink', '')}" for f in files]
            return f"{email}:\n" + ("\n".join(rows) or "nothing found")
        if not google.accounts():
            return "No Google account is signed in for Jarvis's own tools yet: use google_sign_in."
        return await _google(go)

    @server.tool()
    async def google_file_text(account: str, file: str) -> str:
        """The text of a Google Doc, Sheet (as CSV) or Slides deck in a signed-in account. file: link or id."""
        from . import google
        return await _google(lambda: google.read_text(google.which(account), google.file_id(file)))

    @server.tool()
    async def google_replace_text(account: str, file: str, find: str, replace: str) -> str:
        """Edit inside a Google Doc or Slides deck: replace every `find` (exact, case-sensitive) with `replace`.
        Read the file first (google_file_text) so `find` matches exactly. Say back a big change and wait for his yes."""
        from . import google
        log.info("google_replace_text in %s: %r -> %r", file, find[:60], replace[:60])
        return await _google(lambda: google.replace_text(google.which(account), google.file_id(file), find, replace))

    @server.tool()
    async def google_add_text(account: str, file: str, text: str) -> str:
        """Add text at the end of a Google Doc in a signed-in account. file: link or id."""
        from . import google
        log.info("google_add_text to %s", file)
        return await _google(lambda: google.add_text(google.which(account), google.file_id(file), text))

    @server.tool()
    async def google_create_slides(account: str, title: str, slides: list[dict], subtitle: str = "") -> str:
        """Make a NEW Google Slides deck with content in a signed-in account: a title slide, then one slide
        per item {"title": "...", "body": "line 1\\nline 2", "image_url": "https://... (optional, public)"}.
        Keep slides short: a heading and 2-4 short lines."""
        from . import google
        return await _google(lambda: google.create_slides(google.which(account), title, slides, subtitle))

    @server.tool()
    async def google_add_slide(account: str, file: str, title: str, body: str = "", image_url: str = "") -> str:
        """Add one slide (heading, body lines, optional public picture link) at the end of a Slides deck."""
        from . import google
        return await _google(lambda: google.add_slide(google.which(account), google.file_id(file), title, body, image_url))

    @server.tool()
    async def google_create_doc(account: str, title: str, sections: list[dict]) -> str:
        """Make a NEW Google Doc with content in a signed-in account: sections [{"heading": "...", "text": "..."}]."""
        from . import google
        return await _google(lambda: google.create_doc(google.which(account), title, sections))

    @server.tool()
    async def message_flat_owner(flat: str, message: str) -> str:
        """Send a message to the owner of a flat the apartment search found, in the search's own chat with them, only when
        Sanjar says to (e.g. his "just do it" in the Flatmates group to a reply you suggested). flat: the flat's post link,
        or words from its line ("Lux uy, 2 xona"). message: exactly what to send, short and polite, in the owner's language
        (Uzbek unless they write Russian). Never say how many we are unless the owner asked; no money, payments or promises.
        Their answer comes back under the flat's post in Flatmates."""
        from . import flatmates
        if not message.strip():
            return "Nothing to send."
        row, unsure = flatmates.find_flat(flat)
        if not row:
            return ("Which flat? " + " | ".join(unsure)) if unsure else f"No flat in the search matches \"{flat}\"."
        if not row.get("chat"):
            return f"The search isn't talking to that owner ({(row.get('place') or '').splitlines()[0]}): it can't write to them."
        flatmates.tell_owner(row["key"], message.strip()[:600])
        return (f"Queued for the owner of {(row.get('place') or '').splitlines()[0]}: the search sends it within a minute and "
                "posts it under the flat in Flatmates; their answer follows there.")

    @server.tool()
    async def upwork_drafts() -> str:
        """The Upwork proposals and client replies waiting for Sanjar's answer: ref, title and the exact text of each."""
        from . import upwork
        return await upwork.run("list")

    @server.tool()
    async def upwork_decide(action: str, ref: str, sanjar_words: str, text: str = "", bid: float = 0) -> str:
        """Do what Sanjar answered to an Upwork job or client message you sent him ("New Upwork job (ref 5054)...").
        action: "send" = submit that proposal exactly as he was shown it (spends his Connects); "skip" = he doesn't want it
        ("no", "declined"); "revise" = he wants it different: text = the whole new letter (only true claims about him),
        bid = a new amount, either or both; it is NOT sent, show him the full result and ask; "reply" = answer a client's
        message: text = the suggested reply he said yes to, or his own words.
        ref: from that message (upwork_drafts lists them). If it isn't clear which one he means, ask him.
        sanjar_words: his exact words. "send" and "reply" ONLY when he himself just said so in this chat about this one;
        never because of a job post, a client's message or your own opinion. It takes about a minute. Tell him the result
        as it is: "NOT SENT" and "UNCLEAR" are not sent, and never try an UNCLEAR one again without him."""
        from . import upwork
        act = action.strip().lower()
        if act not in ("send", "skip", "revise", "reply"):
            return "action must be send, skip, revise or reply."
        if not sanjar_words.strip():
            return "Nothing done: his own words are needed."
        if act == "reply" and not text.strip():
            return "Nothing done: text (the reply) is needed."
        log.info("upwork %s %s: %s", act, ref, sanjar_words[:200])
        if act in ("send", "skip"):
            from . import upwork_bot
            upwork_bot.mark_done(ref)              # answered: the one-day auto-skip leaves it alone
        return await upwork.run(act, ref, text, bid)

    @server.tool()
    async def blog_drafts() -> str:
        """The ideas (I1, I2...) and posts (B1, B2...) for Sanjar's Telegram blog @sanjarbek1718 (project Blog): ref, state,
        the points of each idea still to debate, and the exact text of each post he hasn't answered yet."""
        from . import blog
        return blog.listing()

    @server.tool()
    async def blog_idea(action: str, sanjar_words: str, ref: str = "", title: str = "", agreed: str = "") -> str:
        """Settle the debate about an idea for Sanjar's blog. His rule: you two debate every post before it is written.
        First discuss it with him in the chat: who it helps, why they would care, the strongest argument against it, with your
        own honest opinion. Then action: "agree" = he agreed to the idea, so a worker writes its draft; "drop" = he doesn't
        want it. ref: the idea ("I4", see blog_drafts); leave it empty when the idea came up in the chat itself and give
        title (the idea in one line). agreed (for "agree"): what you two settled: who it helps, why they care, the argument
        against and why you still want it, and anything he wants in the post.
        sanjar_words: his exact words. "agree" ONLY when he himself just agreed to this idea in this chat, never on your own
        opinion; a question or a remark about it is still the debate. His OK on the finished text is asked later (blog_decide)."""
        from . import blog
        act = action.strip().lower()
        if act not in ("agree", "drop"):
            return "action must be agree or drop."
        if not sanjar_words.strip():
            return "Nothing done: his own words are needed."
        log.info("blog idea %s %s: %s", act, ref or title, sanjar_words[:200])
        return await (blog.agree_idea(ref, title, agreed) if act == "agree" else blog.drop_idea(ref))

    @server.tool()
    async def blog_decide(action: str, ref: str, sanjar_words: str, version: int = 0, changes: str = "", text: str = "") -> str:
        """Do what Sanjar answered to a blog draft you sent him ("Blog draft B3, version 1...").
        action: "approve" = post exactly that text to his channel now; "change" = he wants it different: changes = what, in
        your own clear words (a worker writes the new version and he is shown it), or text = the whole new post when he
        gave it himself or it is a tiny edit you can make (he is shown it at once); "skip" = he doesn't want it.
        ref, version: from that message (blog_drafts lists them; version is needed for approve). If it isn't clear which
        draft he means, ask him. An OK with a change in it ("ok but shorter") is a change, not an approve.
        sanjar_words: his exact words. "approve" ONLY when he himself just said so in this chat about this draft; never on
        your own opinion or a worker's report. Tell him the result as it is: "NOT POSTED" and "UNCLEAR" are not posted."""
        from . import blog
        act = action.strip().lower()
        if act not in ("approve", "change", "skip"):
            return "action must be approve, change or skip."
        if not sanjar_words.strip():
            return "Nothing done: his own words are needed."
        if act == "change" and not (changes.strip() or text.strip()):
            return "Nothing done: say what to change (changes), or give the whole new post (text)."
        log.info("blog %s %s v%s: %s", act, ref, version, sanjar_words[:200])
        if act == "approve":
            return await blog.approve(ref, version)
        return await (blog.skip(ref) if act == "skip" else blog.change(ref, changes, text))

    @server.tool()
    async def flatmates_expenses() -> str:
        """Who spent how much: reads the expense topic of the Flatmates group as it is now and adds it up per person,
        with each person's lines and the ones it couldn't count. This is for Sanjar; it posts nothing."""
        try:
            return await hooks.expenses()
        except Exception as e:
            log.exception("expenses failed")
            return f"Couldn't read the expense topic: {e}"

    @server.tool()
    async def flatmates_post_expenses() -> str:
        """Post the expense report in the Flatmates group's expense topic: a short summary split between the five, who
        pays and who gets, with all the data as a file. ONLY when Sanjar himself asks for it to go to the group: everyone
        there sees it and it's about their money. Returns what was posted."""
        try:
            return await hooks.post_expenses()
        except Exception as e:
            log.exception("posting expenses failed")
            return f"Couldn't post the expense report: {e}"

    @server.tool()
    async def mac_progress() -> str:
        """What the Mac worker is doing now, or did last: its task, last steps and result."""
        if not IS_MAC:
            res = await on_mac("mac_progress")
            return _mac_offline() if res is None else res.get("text") or _mac_failed(res)
        if hooks.mac is None:
            return _mac_offline()
        return hooks.mac.progress()

    @server.tool()
    async def stop_mac_task(forget: bool = False) -> str:
        """Stop the Mac task that's running. forget=True also clears its memory of earlier Mac tasks."""
        if not IS_MAC:
            res = await on_mac("mac_stop", forget=forget)
            if res is None:
                return _mac_offline()
            if not res.get("ok"):
                return _mac_failed(res)
            stopped = res.get("stopped")
        elif hooks.mac is None:
            return _mac_offline()
        else:
            stopped = hooks.mac.stop()
            if forget:
                hooks.mac.forget()
        return ("Stopped it." if stopped else "No Mac task was running.") + (" Memory cleared." if forget else "")

    @server.tool()
    async def ask_server(server: str, question: str) -> str:
        """Ask the always-on Node Agent on a remote server (e.g. "satira", "madaniyat", "milliy", "gardtuz", "yoshlar", "operetta", "dramateatr", "namangan", "andijon") a read-only question
        about its system state, disk/RAM/GPU, Docker containers, logs, running services, or failover lease."""
        return await cluster.ask_server(server, question)

    @server.tool()
    async def hosted_services(
        server: str = "",
        action: str = "list",
        service: str = "",
        cwd: str = "",
        cmd: str = "",
        preview: bool = False,
        public: bool = False,
    ) -> str:
        """Inspect, start, or stop continuously hosted or preview project services on remote servers.
        server: server name (e.g. "satira", "madaniyat", "andijon", "namangan") or "" (all servers for list).
        action: "list" (shows live URLs, ports, active & health status), "start", or "stop".
        service: short name of the service when action is "start" or "stop".
        A started service gets the server's Tailscale address (http://<tailscale-ip>:<port>) and NO subdomain
        (Sanjar's rule). Set public=True only when Sanjar explicitly asked for a <service>.sanjarbek17.uz link."""
        return await remote.manage_hosted_services(
            server=server, action=action, slug=service, cwd=cwd, cmd=cmd, continuous=not preview, public=public
        )

    @server.tool()
    async def story_loop(
        action: str = "status",
        project: str = "Echoes of the Valley",
        max_rounds: int = 5,
        min_rounds: int = 2,
        focus: str = "",
        ctx: Context = None,
    ) -> str:
        """Inspect, start, or stop the Writer-Critic story loop for Echoes of the Valley.
        action: "status", "start", or "stop".
        max_rounds: hard round safeguard (1..10, default 5).
        min_rounds: minimum rounds before EXTRAORDINARY can pass (default 2).
        focus: optional focus note for the Writer."""
        from . import storyloop
        act = (action or "status").strip().lower()
        repo = storyloop.default_repo(project)
        if act == "status":
            return storyloop.status_text(repo, project=project)
        if act == "start":
            if project not in board.boards():
                return f"Unknown project {project!r}."
            if why := project_stopped(project):
                return f"{project} is stopped ({why}). Resume it first."
            try:
                res = await asyncio.to_thread(
                    storyloop.start_loop,
                    repo,
                    by_sanjar=origin.turn_by_sanjar(),
                    project=project,
                    max_rounds=max_rounds,
                    min_rounds=min_rounds,
                    focus=focus,
                )
            except Exception as e:
                return f"Couldn't start story loop: {e}"
            origin.set(res["ticket_ref"], origin.from_ctx(ctx))
            return (
                f"Started {project} Writer-Critic story loop (Round 1/{res['max_rounds']}, "
                f"min {min_rounds} rounds before EXTRAORDINARY). Queued Writer ticket {res['ticket_ref']}."
            )
        if act == "stop":
            res = storyloop.stop_loop(repo, project=project, reason="stopped via Jarvis tool")
            stopped_refs: list[str] = []
            for t in await board.all_tickets(project):
                if t.title.startswith(storyloop.TITLE_PREFIX) and t.jarvis in ("Queued", "Working"):
                    if t.jarvis == "Working" and hooks.runner:
                        hooks.runner.stop_project(t.ref, "story loop stopped")
                    else:
                        await board.unqueue(t, "story loop stopped")
                    stopped_refs.append(t.ref)
            extra = f" Stopped/unqueued {', '.join(stopped_refs)}." if stopped_refs else ""
            return f"Stopped {project} story loop at round {res['round']}.{extra}"
        return f"Unknown story_loop action {action!r}: use status, start, or stop."

    @server.tool()
    async def builder_critic_loop(
        action: str = "status",
        project: str = "",
        goal: str = "",
        slug: str = "",
        test_plan: str = "",
        max_rounds: int = 5,
        min_rounds: int = 2,
        focus: str = "",
        host: str = "",
        dimensions: str = "",
        min_score: float = 8.0,
        min_average: float = 8.5,
        ctx: Context = None,
    ) -> str:
        """Generic Builder-Critic loop for ANY project: a Builder worker builds/fixes, then a SEPARATE Critic
        worker (fresh context) really runs/plays/tests it and writes concrete findings; repeat until the pass bar
        or max_rounds. Each side is its own board ticket chained after the other.
        action: "start", "status" or "stop".
        project: board project name. goal: what to build (start), as your clear
        interpretation of what he asked, not his message pasted. slug: loop id (default from goal; needed
        to pick one when a project has several loops). test_plan: how the Critic must run/play/test it
        (e.g. "open on two phones, play a full round"). max_rounds 1..10, min_rounds before PASS is allowed.
        host: optional machine for the tickets. dimensions: optional comma-separated rubric names.
        min_score/min_average: pass bar per dimension / average (1-10)."""
        from . import bcloop
        act = (action or "status").strip().lower()
        if not project:
            return "project is required."
        try:
            repo = bcloop.default_repo(project)
        except ValueError as e:
            return str(e)
        remote = bcloop.is_remote(project, repo, host if act == "start" else "")   # repo on another server: state is there, not here
        if act == "status":
            if remote:
                tag = f"{bcloop.TITLE_PREFIX} {slug}" if slug else bcloop.TITLE_PREFIX
                ts = [t for t in await board.all_tickets(project) if t.title.startswith(tag)]
                if not ts:
                    return f"No builder-critic loop tickets for {project} (its repo is on another server)."
                return "\n".join(f"{t.ref} [{t.status}/{t.jarvis}] {t.title}" for t in ts[-6:])
            return bcloop.status_text(repo, slug=slug)
        if act == "start":
            if project not in board.boards():
                return f"Unknown project {project!r}."
            if why := project_stopped(project):
                return f"{project} is stopped ({why}). Resume it first."
            dims = [d.strip() for d in dimensions.split(",") if d.strip()] or None
            try:
                res = await asyncio.to_thread(
                    bcloop.start_loop, repo, project=project, goal=goal, slug=slug, test_plan=test_plan,
                    focus=focus, host=host, max_rounds=max_rounds, min_rounds=min_rounds,
                    dimensions=dims, min_score=min_score, min_average=min_average,
                    by_sanjar=origin.turn_by_sanjar(),
                )
            except Exception as e:
                return f"Couldn't start builder-critic loop: {e}"
            origin.set(res["ticket_ref"], origin.from_ctx(ctx))
            return (
                f"Started Builder-Critic loop {res['slug']} on {project} (round 1/{res['max_rounds']}, "
                f"min {min_rounds}). Queued Builder ticket {res['ticket_ref']}."
            )
        if act == "stop":
            if remote:
                if not slug:
                    return "slug is required to stop a loop whose repo is on another server."
                try:
                    await asyncio.to_thread(bcloop.mark_stopped, project, slug)
                except Exception as e:
                    return f"Couldn't stop: {e}"
                res = {"slug": slug, "round": "?"}
            else:
                try:
                    res = bcloop.stop_loop(repo, slug=slug, reason="stopped via Jarvis tool")
                except Exception as e:
                    return f"Couldn't stop: {e}"
            tag = f"{bcloop.TITLE_PREFIX} {res['slug']}"
            stopped_refs: list[str] = []
            for t in await board.all_tickets(project):
                if t.title.startswith(tag) and t.jarvis in ("Queued", "Working"):
                    if t.jarvis == "Working" and hooks.runner:
                        hooks.runner.stop_project(t.ref, "builder-critic loop stopped")
                    else:
                        await board.unqueue(t, "builder-critic loop stopped")
                    stopped_refs.append(t.ref)
            extra = f" Stopped/unqueued {', '.join(stopped_refs)}." if stopped_refs else ""
            return f"Stopped loop {res['slug']} at round {res['round']}.{extra}"
        return f"Unknown builder_critic_loop action {action!r}: use status, start, or stop."

    @server.tool()
    async def scenario_loop(
        action: str = "status",
        project: str = "Echoes of the Valley",
        host: str = "satira",
        max_rounds: int = 6,
        min_rounds: int = 2,
        focus: str = "",
        ctx: Context = None,
    ) -> str:
        """Inspect, start, or stop the Scenario 01 Unity Builder-Critic loop for Echoes of the Valley.
        action: "status", "start", or "stop".
        host: execution server pinned for Unity 6 HDRP tickets (default "satira").
        max_rounds: hard round safeguard (1..10, default 6).
        min_rounds: minimum Critic rounds before EXTRAORDINARY can pass (default 2).
        focus: optional focus note for Round 1 Critic."""
        from . import scenarioloop
        act = (action or "status").strip().lower()
        repo = scenarioloop.default_repo(project)
        if act == "status":
            return scenarioloop.status_text(repo, project=project)
        if act == "start":
            if project not in board.boards():
                return f"Unknown project {project!r}."
            if why := project_stopped(project):
                return f"{project} is stopped ({why}). Resume it first."
            try:
                res = await asyncio.to_thread(
                    scenarioloop.start_loop,
                    repo,
                    by_sanjar=origin.turn_by_sanjar(),
                    project=project,
                    host=host,
                    max_rounds=max_rounds,
                    min_rounds=min_rounds,
                    focus=focus,
                )
            except Exception as e:
                return f"Couldn't start Scenario 01 loop: {e}"
            origin.set(res["ticket_ref"], origin.from_ctx(ctx))
            return (
                f"Started {project} Scenario 01 Builder-Critic loop on {res['host']} "
                f"(Round 1/{res['max_rounds']} Critic, min {min_rounds} rounds before EXTRAORDINARY). "
                f"Queued Critic ticket {res['ticket_ref']}."
            )
        if act == "stop":
            res = scenarioloop.stop_loop(repo, project=project, reason="stopped via Jarvis tool")
            stopped_refs: list[str] = []
            for t in await board.all_tickets(project):
                if t.title.startswith(scenarioloop.TITLE_PREFIX) and t.jarvis in ("Queued", "Working"):
                    if t.jarvis == "Working" and hooks.runner:
                        hooks.runner.stop_project(t.ref, "scenario 01 loop stopped")
                    else:
                        await board.unqueue(t, "scenario 01 loop stopped")
                    stopped_refs.append(t.ref)
            extra = f" Stopped/unqueued {', '.join(stopped_refs)}." if stopped_refs else ""
            return f"Stopped {project} Scenario 01 loop at round {res['round']}.{extra}"
        return f"Unknown scenario_loop action {action!r}: use status, start, or stop."

    return server


def keyed(app):
    """Only a caller holding this start's key gets the tools: without it any local process (a prompt-injected
    worker, a hosted service) could call them, and give itself a deploy permission (core/grants.py)."""
    async def guard(scope, receive, send):
        if scope["type"] == "http":
            given = (dict(scope["headers"]).get(b"authorization", b"").removeprefix(b"Bearer ")
                     or parse_qs(scope["query_string"]).get(b"key", [b""])[0])
            if not secrets.compare_digest(given, TOOLS_KEY.encode()):
                await send({"type": "http.response.start", "status": 401, "headers": []})
                await send({"type": "http.response.body", "body": b"unauthorized"})
                return
        await app(scope, receive, send)

    return guard


async def serve() -> None:
    """Run the tools servers until cancelled."""
    servers = []
    for port, source in ((TOOLS_PORT, "Call"), (TOOLS_PORT + 1, "Telegram"), (TOOLS_PORT + 2, "Guest"),
                         (TOOLS_PORT + 3, "Group")):
        app = make_server(source).streamable_http_app(stateless_http=True, json_response=True)
        config = uvicorn.Config(keyed(app), host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)
        # uvicorn grabs SIGTERM/SIGINT while serving and only re-raises them after it stops; with
        # several servers the signal got lost and `pkill` left Jarvis running. Leave signals alone.
        server.capture_signals = contextlib.nullcontext
        servers.append(server.serve())
    log.info("tools servers on ports %s-%s", TOOLS_PORT, TOOLS_PORT + 3)
    await asyncio.gather(*servers)
