"""Chat slash commands for switching AI engine / account and listing available commands.

Shared by Telegram (`jarvis.py`) and the Jarvis app/website backend (`core/appserver.py`)
so `/help`, `/engine`, `/switch`, `/claude`, `/gemini`, `/account` behave identically in every chat
and sync across Mac, Andijon, and Namangan.
"""
import asyncio
import contextlib
import time

from . import accounts, cluster, runner, usagewatch
from .config import JARVIS_ENGINE, NODE_NAME

ENGINE_COMMANDS = frozenset({
    "/engine",
    "/switch",
    "/claude",
    "/gemini",
    "/antigravity",
    "/agy",
    "/account",
    "/accounts",
})
HELP_COMMANDS = frozenset({
    "/help",
    "/commands",
})
ALL_COMMANDS = ENGINE_COMMANDS | HELP_COMMANDS

_COMMAND_SECTIONS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "Engine & Accounts (Telegram + App/Web)",
        (
            ("`/help [topic]` (or `/commands`)", "show available commands, or filter by topic or command"),
            ("`/engine [claude|gemini|auto|status]`", "show active engine & accounts, switch engine, or restore default"),
            ("`/switch [claude|gemini|auto|account|<#|email>|next]`", "toggle engine or switch Antigravity account"),
            ("`/claude [auto|status]`", "switch to Claude CLI, view status, or restore default"),
            ("`/gemini [auto|status|<#|email>|next]` (or `/antigravity`, `/agy`)", "switch to Antigravity (Gemini) or pick an account"),
            ("`/account [next|<#|email>|status]` (or `/accounts`)", "list Antigravity accounts & quotas or rotate/select one"),
        ),
    ),
    (
        "Board & Workers (Telegram)",
        (
            ("`/status [project]`", "show active workers, queue, and projects portal link"),
            ("`/stop <project|mac>`", "stop running worker(s) for a project or the active Mac task"),
        ),
    ),
    (
        "Security, Calls & Auth (Telegram)",
        (
            ("`/guard [off|status|test]` (or `/unguard`)", "arm, disarm, inspect, or test Mac security guard"),
            ("`/logoutall`", "end all active app, website, and Mac control logins"),
            ("`/call`", "ask Jarvis to call you on Telegram (when outbound calls are enabled)"),
            ("`/transcript`", "show transcript of the latest phone call"),
            ("`/2fa <password>`", "send 2FA password for a waiting Telegram login (message deleted right away)"),
            ("`/joblogin [code]`", "sign in the +7 906 Upwork hunter account (QR by default, or `code`)"),
            ("`/jobcode <1-2-3-4-5>`", "submit login code for the +7 906 hunter account (message deleted right away)"),
        ),
    ),
    (
        "Chat Session (Telegram)",
        (
            ("`/clear`", "save key takeaways to core memory and clear the current Telegram chat"),
        ),
    ),
)

_STATUS_WORDS = frozenset({"status", "info", "list", "ls", "help", "?"})
_AUTO_WORDS = frozenset({"auto", "default", "reset", "off"})
_ON_WORDS = frozenset({"on", "switch", "use"})
_NEXT_WORDS = frozenset({"next", "auto", "switch", "rotate"})


def parse_command(text: str) -> tuple[str, str] | None:
    """Parse a slash command if `text` starts with a supported shared chat command."""
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped.split(None, 1)
    cmd = parts[0].split("@", 1)[0].lower()
    if cmd not in ALL_COMMANDS:
        return None
    arg = parts[1].strip() if len(parts) > 1 else ""
    return cmd, arg


def is_command(text: str) -> bool:
    """Return True if `text` is a shared chat slash command."""
    return parse_command(text) is not None


def help_text(topic: str = "") -> str:
    """Format available Jarvis slash commands, optionally filtered by topic or command name."""
    raw_topic = (topic or "").strip()
    query = "" if raw_topic.lower() in ("", "all") else raw_topic.lower().lstrip("/")
    blocks: list[str] = []
    for title, items in _COMMAND_SECTIONS:
        if not query or query in title.lower():
            matched = items
        else:
            matched = tuple(
                (syntax, desc) for syntax, desc in items
                if query in syntax.lower() or query in desc.lower()
            )
        if not matched:
            continue
        lines = [f"**{title}**"] + [f"- {syntax} — {desc}" for syntax, desc in matched]
        blocks.append("\n".join(lines))

    if not blocks and query:
        return f"⚠️ No command matching `{raw_topic}`.\n\n{help_text('')}"

    header = "**Jarvis Commands**" if not query else f"**Jarvis Commands matching `{raw_topic}`**"
    footer = (
        "Send `/help` for all commands."
        if query
        else "App/website chats support `/help` and engine/account commands; others run in Telegram."
    )
    return f"{header}\n\n" + "\n\n".join(blocks) + f"\n\n{footer}"


def _engine_label(engine: str) -> str:
    return "Antigravity (Gemini)" if (engine or "").strip().lower() == "antigravity" else "Claude"


def _sync_note(synced_nodes: list[str]) -> str:
    return accounts.sync_note(synced_nodes, fmt=lambda n: f"`{n}`")


def _clear_runner_hold() -> None:
    with contextlib.suppress(Exception):
        runner.clear_limit_hold()


def _format_account_line(idx: int, item: dict) -> str:
    parts: list[str] = []
    if item["active"]:
        parts.append("✅ active")
    if item["limited"]:
        until = float(item.get("limited_until") or 0.0)
        at = usagewatch._day(until) if until > time.time() else "later"
        parts.append(f"⚠️ limited until {at}")
    elif not item["active"]:
        parts.append("available")
    q5 = item.get("quota_5h_remaining")
    qw = item.get("quota_weekly_remaining")
    if q5 is not None:
        parts.append(f"5h: {float(q5):.0%}")
    elif item.get("quota_5h_reset"):
        parts.append("5h: reset")
    if qw is not None:
        rw = float(item.get("quota_weekly_resets_at") or 0.0)
        wk = f"weekly: {float(qw):.0%}" + (f" (resets {usagewatch._day(rw)})" if rw > time.time() else "")
        parts.append(wk)
    return f"- `{idx}.` `{item['email']}` — " + " · ".join(parts)


async def _accounts_text() -> str:
    await asyncio.to_thread(accounts.reconcile_local, True)
    items = accounts.status_summary()
    eff = accounts.active_engine(JARVIS_ENGINE)
    pref = accounts.manual_engine()
    mode = "manual" if pref else ("auto fallback" if accounts.is_claude_fallback(JARVIS_ENGINE) else "default")
    lines = [f"**Antigravity accounts** (engine: **{_engine_label(eff)}**, {mode})"]
    if not items:
        lines.append("- No Antigravity accounts saved yet.")
    else:
        for idx, item in enumerate(items, 1):
            lines.append(_format_account_line(idx, item))
        lines.append("Switch with `/account 2`, `/account next`, or `/account <email>`.")
    return "\n".join(lines)


async def _status_text() -> str:
    await asyncio.to_thread(accounts.reconcile_local, True)
    eff = accounts.active_engine(JARVIS_ENGINE)
    pref = accounts.manual_engine()
    fb = accounts.fallback_info()
    if pref:
        mode = "manual"
    elif fb["active"]:
        until = float(fb.get("until") or 0.0)
        at = usagewatch._day(until) if until > time.time() else "reset"
        mode = f"auto fallback until {at}"
    else:
        mode = f"default (`{JARVIS_ENGINE}`)"

    items = accounts.status_summary()
    cur = next((x for x in items if x["active"]), None)
    ready = sum(1 for x in items if not x["limited"])
    lines = [f"**Engine:** **{_engine_label(eff)}** ({mode})"]
    if items:
        cur_email = cur["email"] if cur else "none"
        lines.append(f"**Antigravity account:** `{cur_email}` ({ready}/{len(items)} available)")
        for idx, item in enumerate(items, 1):
            lines.append(_format_account_line(idx, item))
    else:
        lines.append("**Antigravity accounts:** none saved")
    lines.append(
        "Commands: `/help`, `/claude`, `/gemini`, `/engine auto`, `/switch`, `/account next`, `/account <#|email>`."
    )
    return "\n".join(lines)


def _format_account_error(reason: str) -> str:
    if reason.startswith("ambiguous_account:"):
        query = reason.split(":", 1)[1]
        matches = [e for e in accounts.list_emails() if query.lower() in e]
        opts = ", ".join(f"`{m}`" for m in matches)
        return f"⚠️ `{query}` matches multiple accounts: {opts}. Be more specific or use `/account`."
    known = ", ".join(f"`{e}`" for e in accounts.list_emails()) or "none"
    return f"⚠️ Couldn't switch Antigravity account ({reason}). Saved accounts: {known}."


async def _do_switch_engine(target: str) -> str:
    res = await accounts.switch_engine(target)
    if not res.switched:
        if res.reason == "claude_cli_missing":
            return "⚠️ Claude CLI (`claude`) isn't installed on this host, so I couldn't switch to Claude."
        if res.reason == "agy_cli_missing":
            return "⚠️ Antigravity CLI (`agy`) isn't configured on this host, so I couldn't switch to Antigravity."
        return f"⚠️ Couldn't switch engine ({res.reason})."
    _clear_runner_hold()
    label = _engine_label(res.new_engine)
    mode = "default" if not res.preferred_engine else "manual"
    sync = _sync_note(res.synced_nodes)
    acct_note = ""
    if res.new_engine == "antigravity" and res.active_email:
        if res.account_switched:
            acct_note = f" Account switched from `{res.old_email or 'none'}` to `{res.active_email}`."
        else:
            acct_note = f" Active account: `{res.active_email}`."
    warn = " ⚠️ Note: saved Antigravity account(s) still show a quota limit." if res.account_limited else ""
    if res.changed:
        return (
            f"✅ Switched engine from **{_engine_label(res.old_engine)}** to **{label}** ({mode})."
            f"{acct_note}{sync}{warn}"
        )
    return f"✅ Engine is **{label}** ({mode}).{acct_note}{sync}{warn}"


def _format_account_success(res: accounts.SwitchResult) -> str:
    if not res.target_limited:
        _clear_runner_hold()
    sync = _sync_note(res.synced_nodes)
    cur_eng = accounts.active_engine(JARVIS_ENGINE)
    eng_note = ""
    if res.returned_from_fallback:
        eng_note = " Exited Claude fallback and switched back to **Antigravity (Gemini)**."
    elif cur_eng == "claude":
        eng_note = " Engine is still **Claude** (send `/gemini` to switch engine)."
    limit_note = " ⚠️ Note: this account is currently quota-limited." if res.target_limited else ""
    if res.newly_switched:
        return (
            f"✅ Switched Antigravity account from `{res.old_email or 'none'}` to `{res.new_email}`."
            f"{eng_note}{sync}{limit_note}"
        )
    return f"✅ Antigravity account is already `{res.new_email}`.{eng_note}{sync}{limit_note}"


async def _do_switch_account(spec: str) -> str:
    res = await accounts.switch_to_account(spec)
    if not res.switched:
        return _format_account_error(res.reason)
    engine_note = ""
    if accounts.active_engine(JARVIS_ENGINE) == "claude":
        # Choosing an Antigravity account means "use Gemini on this account": move the engine too.
        eng = await accounts.switch_engine("antigravity")
        if eng.switched:
            engine_note = " Engine switched from **Claude** to **Antigravity (Gemini)**."
    return _format_account_success(res) + engine_note


async def execute(text: str) -> str:
    """Run a shared slash command (`/help`, engine/account controls) and return the formatted reply."""
    parsed = parse_command(text)
    if not parsed:
        return ""
    cmd, arg = parsed
    low = arg.lower()

    if cmd in HELP_COMMANDS:
        return help_text(arg)

    if cmd == "/claude":
        if not low or low in _ON_WORDS:
            return await _do_switch_engine("claude")
        if low in _STATUS_WORDS:
            return await _status_text()
        if low in _AUTO_WORDS:
            return await _do_switch_engine("auto")
        return "Use `/claude` to switch to Claude, `/claude auto` to restore default, or `/engine` for status."

    if cmd in ("/gemini", "/antigravity", "/agy"):
        if not low or low in _ON_WORDS:
            return await _do_switch_engine("antigravity")
        if low in _STATUS_WORDS:
            return await _status_text()
        if low in _AUTO_WORDS:
            return await _do_switch_engine("auto")
        eng_res = await accounts.switch_engine("antigravity")
        if not eng_res.switched:
            return await _do_switch_engine("antigravity")
        _clear_runner_hold()
        target = "" if low in _NEXT_WORDS else arg
        acct_reply = await _do_switch_account(target)
        return f"✅ Switched engine to **Antigravity (Gemini)**.\n{acct_reply}"

    if cmd in ("/account", "/accounts"):
        if not low or low in _STATUS_WORDS:
            return await _accounts_text()
        if low in _NEXT_WORDS:
            return await _do_switch_account("")
        return await _do_switch_account(arg)

    if cmd == "/engine":
        if not low or low in _STATUS_WORDS:
            return await _status_text()
        if accounts.normalize_engine(arg):
            return await _do_switch_engine(arg)
        email, err = await asyncio.to_thread(accounts.resolve_account, arg)
        if not err and email:
            return await _do_switch_account(email)
        return f"⚠️ Unknown engine `{arg}`. Use `/engine claude`, `/engine gemini`, `/engine auto`, or `/account`."

    if cmd == "/switch":
        if not low:
            return await _do_switch_engine("")
        if low in _STATUS_WORDS:
            return await _status_text()
        if accounts.normalize_engine(arg):
            return await _do_switch_engine(arg)
        if low in ("account", "accounts", *_NEXT_WORDS):
            return await _do_switch_account("")
        res = await accounts.switch_to_account(arg)
        if res.switched:
            return _format_account_success(res)
        known = ", ".join(f"`{e}`" for e in accounts.list_emails()) or "none"
        return (
            f"⚠️ Couldn't match `{arg}` to an engine (`claude`, `gemini`, `auto`) or Antigravity account "
            f"({res.reason}). Saved accounts: {known}."
        )

    return ""
