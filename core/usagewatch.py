"""The shared Claude and Gemini usage windows, told to Sanjar (tickets e6e75d74, 0965df43).

Tracks 5-hour and weekly limits across engines:
- Claude: rate_limit_event stream events (workers, Mac worker, brain)
- Gemini / Antigravity: local Language Server daemon quota summary (RetrieveUserQuotaSummary)

At most one note per window and event:
- close: utilization reached WARN_AT (80%),
- hit: the window refused work (with the reset time),
- reset: the reset time passed after a hit: work goes on.
Notes go straight to Sanjar (Telegram + app), not through the brain, so they're never held back.
"""
import asyncio
import contextlib
import json
import logging
import os
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable

from .config import (
    AGY_BRAIN_MODEL,
    AGY_CLI,
    AGY_WORKER_MODEL,
    CLAUDE_BRAIN_MODEL,
    JARVIS_ENGINE,
    STATE,
    format_model_name,
)

log = logging.getLogger("jarvis.usagewatch")
FILE = STATE / "usage_watch.json"     # {"window", "util", "warned", "hit", "reset_due", "gemini": {...}}
WARN_AT = 0.8
# After a 5-hour hit, Antigravity's bucket refills a trickle (0% -> ~1% within minutes) long before its
# reset time; the next request uses it up again. So a hit window only counts as reset once its reset
# time has passed or the bucket is back to at least this much (a real early reset), ticket afbdc95d.
GEMINI_RESUME_AT = float(os.environ.get("GEMINI_RESUME_AT", 0.25))
# The weekly bucket trickles back the same way after a weekly hit (0% -> 0.3% within minutes); below
# this it still counts as used up until its reset time (ticket 0f7d5ebb).
GEMINI_WEEKLY_RESUME_AT = float(os.environ.get("GEMINI_WEEKLY_RESUME_AT", 0.05))
GEMINI_CACHE_TTL = int(os.environ.get("GEMINI_CACHE_TTL", 30))  # seconds to cache live Gemini quota
DAEMON_DIRS = [
    Path.home() / ".gemini" / "antigravity" / "daemon",
    Path.home() / ".gemini" / "antigravity-cli" / "daemon",
]
_last_gemini_fail = 0.0
_gemini_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None


def capture_loop() -> None:
    """Remember the active event loop so thread-offloaded refreshes can schedule notes."""
    global _loop
    with contextlib.suppress(RuntimeError):
        _loop = asyncio.get_running_loop()


def _load() -> dict:
    try:
        return json.loads(FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(s: dict) -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_name(f".{FILE.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(json.dumps(s))
    tmp.replace(FILE)


def _at(ts: float) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


def _day(ts: float) -> str:
    """"14:00" if that's today, else "Sat 14:00"."""
    if time.strftime("%Y%m%d", time.localtime(ts)) == time.strftime("%Y%m%d"):
        return _at(ts)
    return time.strftime("%a %H:%M", time.localtime(ts))


# --- Gemini quota extraction & live retrieval --------------------------------------------------

def parse_gemini_quota_summary(raw: dict) -> dict | None:
    """Parses RetrieveUserQuotaSummary or `agy usage --json` response into a standardized structure."""
    if not isinstance(raw, dict):
        return None
    groups = (
        ((raw.get("command") or {}).get("data") or {}).get("groups")
        or (raw.get("response") or {}).get("groups")
        or raw.get("groups")
        or []
    )
    gemini_group = next(
        (g for g in groups if "gemini" in (g.get("displayName") or g.get("name") or "").lower()),
        None,
    )
    if not gemini_group and groups:
        gemini_group = groups[0]
    if not gemini_group:
        return None

    buckets = gemini_group.get("buckets") or []
    b5h = next(
        (b for b in buckets if (b.get("bucketId") or b.get("id")) == "gemini-5h" or b.get("window") == "5h"),
        None,
    )
    bwk = next(
        (b for b in buckets if (b.get("bucketId") or b.get("id")) == "gemini-weekly" or b.get("window") == "weekly"),
        None,
    )

    def _parse_bucket(bucket: dict) -> tuple[float, float]:
        raw_rem = bucket.get("remainingFraction")
        if raw_rem is None:
            raw_rem = bucket.get("remaining_fraction")
        rem = float(raw_rem if raw_rem is not None else 1.0)
        reset_ts = 0.0
        raw_reset = bucket.get("resetTime") or bucket.get("reset_time")
        if raw_reset:
            try:
                reset_ts = max(0.0, datetime.fromisoformat(str(raw_reset).replace("Z", "+00:00")).timestamp())
            except Exception:
                reset_ts = 0.0
        return rem, reset_ts

    res = {}
    if b5h:
        rem, reset_ts = _parse_bucket(b5h)
        res["gemini_5h"] = {
            "utilization": round(max(0.0, 1.0 - rem), 4),
            "remaining": round(rem, 4),
            "resets_at": reset_ts,
            "status": "rejected" if rem <= 0.0 else "allowed",
        }
    if bwk:
        rem, reset_ts = _parse_bucket(bwk)
        res["gemini_weekly"] = {
            "utilization": round(max(0.0, 1.0 - rem), 4),
            "remaining": round(rem, 4),
            "resets_at": reset_ts,
        }
    return res if res else None


def _fetch_gemini_quota_cli(timeout: float = 12.0) -> dict | None:
    """Fallback when no local IDE Language Server daemon is reachable: query `agy usage --json`."""
    cli = AGY_CLI or "agy"
    exe = cli if Path(cli).is_file() else shutil.which(cli)
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "usage", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except Exception as e:
        log.debug("agy usage cli failed: %s", type(e).__name__)
        return None
    if not proc.stdout.strip():
        return None
    try:
        raw = json.loads(proc.stdout)
    except ValueError:
        return None
    return parse_gemini_quota_summary(raw)


fetch_gemini_quota_cli = _fetch_gemini_quota_cli


def fetch_gemini_quota() -> dict | None:
    """Reads live Gemini quota from the local Antigravity Language Server daemon, or `agy usage --json`.
    Returns parsed dict with gemini_5h and gemini_weekly, or None if unavailable."""
    from . import accounts

    hub_files = []
    for d in DAEMON_DIRS:
        if d.exists():
            hub_files.extend(d.glob("hub_*.json"))
    hub_files = sorted(hub_files, key=lambda p: p.stat().st_mtime, reverse=True)
    switched_at = float((accounts.load_applied() or {}).get("switched_at") or 0.0)

    if hub_files:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        for hf in hub_files:
            try:
                if switched_at and hf.stat().st_mtime < switched_at:
                    continue
                info = json.loads(hf.read_text())
                port = info.get("httpsPort")
                token = info.get("csrfToken")
                if not port or not token:
                    continue
                url = f"https://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
                req = urllib.request.Request(
                    url, data=b"{}",
                    headers={"Content-Type": "application/json", "x-codeium-csrf-token": token}
                )
                with urllib.request.urlopen(req, context=ctx, timeout=3) as resp:
                    raw = json.loads(resp.read().decode())
                    parsed = parse_gemini_quota_summary(raw)
                    if parsed:
                        return parsed
            except Exception:
                continue
    return fetch_gemini_quota_cli()


# --- Claude quota extraction -------------------------------------------------------------------

# Live Claude usage (ticket 32b91210): the same numbers as Claude Code's /usage, read from the
# account's OAuth usage endpoint. rate_limit_event readings only come while Claude is working and
# share the top-level window with Gemini, so the app couldn't show Claude's own 5-hour and weekly use.
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_USAGE_TTL = int(os.environ.get("CLAUDE_USAGE_TTL", 60))   # seconds a live reading is reused
CLAUDE_CREDENTIALS = Path.home() / ".claude" / ".credentials.json"
_claude_live: dict = {"data": None, "at": 0.0}
_claude_lock = threading.Lock()


def _claude_oauth_token() -> str:
    """The Claude Code login's access token: the macOS keychain, else ~/.claude/.credentials.json,
    else the shared setup-token in CLAUDE_CODE_OAUTH_TOKEN. "" if none is usable."""
    raw = ""
    if sys.platform == "darwin":
        with contextlib.suppress(Exception):
            raw = subprocess.run(["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                                 capture_output=True, text=True, timeout=5).stdout
    if not raw.strip():
        with contextlib.suppress(OSError):
            raw = CLAUDE_CREDENTIALS.read_text()
    with contextlib.suppress(ValueError, AttributeError, TypeError):
        oauth = json.loads(raw).get("claudeAiOauth") or {}
        expires = float(oauth.get("expiresAt") or 0) / 1000
        if oauth.get("accessToken") and (not expires or expires > time.time()):
            return oauth["accessToken"]
    return os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")


def _iso_ts(value) -> float:
    with contextlib.suppress(ValueError, TypeError):
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    return 0.0


def parse_claude_usage(raw: dict) -> dict | None:
    """{five_hour: {util, resets_at}, seven_day: {util, resets_at}} from the usage endpoint's answer."""
    if not isinstance(raw, dict):
        return None
    out = {}
    for key in ("five_hour", "seven_day"):
        win = raw.get(key)
        if isinstance(win, dict) and win.get("utilization") is not None:
            out[key] = {"util": max(0.0, min(1.0, float(win["utilization"]) / 100)),
                        "resets_at": _iso_ts(win.get("resets_at"))}
    return out if "five_hour" in out else None


def fetch_claude_usage() -> dict | None:
    """Reads Claude's live 5-hour and weekly usage, or None if there's no login or no answer."""
    token = _claude_oauth_token()
    if not token:
        return None
    req = urllib.request.Request(CLAUDE_USAGE_URL, headers={
        "Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20",
        "Content-Type": "application/json", "User-Agent": "jarvis-usage/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return parse_claude_usage(json.loads(resp.read().decode()))
    except Exception as e:
        log.debug("claude usage: %s", str(e)[:200])
        return None


def _refresh_claude_live() -> None:
    try:
        data = fetch_claude_usage()
        if data:
            data["seen_at"] = time.time()
            _claude_live["data"] = data
    finally:
        _claude_lock.release()


def claude_usage(wait: bool = False) -> dict | None:
    """The last live Claude reading. When it's older than CLAUDE_USAGE_TTL a refresh starts in the
    background (the app server never waits on the network); wait=True reads it right away instead."""
    now = time.time()
    if now - _claude_live["at"] >= CLAUDE_USAGE_TTL and _claude_lock.acquire(blocking=False):
        _claude_live["at"] = now
        if wait:
            _refresh_claude_live()
        else:
            threading.Thread(target=_refresh_claude_live, daemon=True, name="claude-usage").start()
    data = _claude_live["data"]
    if data and data["five_hour"]["resets_at"] and now > data["five_hour"]["resets_at"]:
        data = {**data, "five_hour": {"util": 0.0, "resets_at": 0.0}}   # that window reset since the reading
    return data


# --- Pausing workers at 80% of a Claude window (ticket b9f896e7) -------------------------------
# Sanjar: "we should stop the workers if the limit is 80% for the claude accounts". When Claude's 5-hour or
# weekly window reaches PAUSE_AT, the runner stops the workers running on Claude (they go back to Queued and
# continue in the same session later) and starts none until a reading shows it below PAUSE_AT again (its
# window reset). The rest is left for Jarvis's own chat. One note when it pauses, one when it resumes.
PAUSE_AT = float(os.environ.get("CLAUDE_PAUSE_AT", 0.8))     # 0 (or 1 and above) turns it off


def claude_over(now: float | None = None) -> dict:
    """{kind: "5-hour"|"weekly", util, until} when a Claude window is at PAUSE_AT or more, else {}.
    Reads the newest reading of each window: the live usage endpoint and the workers' rate_limit_events."""
    if not 0 < PAUSE_AT < 1:
        return {}
    now = time.time() if now is None else now
    readings = []                                   # (kind, util, resets_at, seen_at)
    live = claude_usage()
    if live:
        for key, kind in (("five_hour", "5-hour"), ("seven_day", "weekly")):
            win = live.get(key) or {}
            if win:
                readings.append((kind, float(win.get("util") or 0), float(win.get("resets_at") or 0),
                                 float(live.get("seen_at") or 0)))
    s = _load()
    if s.get("engine") == "claude":
        readings.append(("5-hour", float(s.get("util") or 0), float(s.get("window") or 0), float(s.get("seen_at") or 0)))
    if s.get("week_resets"):
        readings.append(("weekly", float(s.get("week_util") or 0), float(s["week_resets"]),
                         float(s.get("week_seen_at") or 0)))
    latest: dict[str, tuple[float, float, float]] = {}
    for kind, util, resets, seen in readings:
        if resets <= now:                           # that window has reset since this reading
            continue
        if kind not in latest or seen > latest[kind][2]:
            latest[kind] = (util, resets, seen)
    over = [(resets, kind, util) for kind, (util, resets, _) in latest.items() if util >= PAUSE_AT]
    if not over:
        return {}
    resets, kind, util = max(over)                  # the window that keeps it paused longest
    return {"kind": kind, "util": util, "until": resets}


def claude_pause() -> dict:
    """The current 80% pause ({kind, util, until, since, refs}) or {}."""
    return _load().get("claude_pause") or {}


def start_claude_pause(over: dict, stopped: list[str] = (), gemini_checked: bool = False) -> str:
    """Record (or update) the pause; the note for Sanjar the first time only ("" after that)."""
    s = _load()
    cur = s.get("claude_pause") or {}
    first = not cur
    cur.update(kind=over["kind"], util=over["util"], until=over["until"])
    cur.setdefault("since", time.time())
    cur["refs"] = sorted(set(cur.get("refs") or []) | set(stopped))
    s["claude_pause"] = cur
    _save(s)
    if not first:
        return ""
    if stopped:
        what = f"I stopped {len(stopped)} running worker{'s' if len(stopped) > 1 else ''} ({', '.join(stopped)}) and paused the queue"
    else:
        what = "I paused the workers"
    gem = (" No Gemini account has free usage either; I switch to Gemini as soon as one does."
           if gemini_checked else "")
    return (f"⏸ Claude's {over['kind']} usage reached {over['util']:.0%}, so {what}. They carry on by themselves "
            f"after {_day(over['until'])}, when it resets.{gem}")


def end_claude_pause(engine: str = "claude") -> str:
    """Clear the pause; the note for Sanjar ("" if there was none)."""
    s = _load()
    cur = s.pop("claude_pause", None)
    if not cur:
        return ""
    _save(s)
    if engine != "claude":
        return ""      # back on Gemini: the switch itself is told ("🔄 ... switching back"), not twice
    return f"▶️ Claude's usage is below {PAUSE_AT:.0%} again. Workers are running again."


def five_hour(info: dict) -> dict:
    """{utilization, resetsAt, status} of the 5-hour window from one rate_limit_info, or {}."""
    win = ((info or {}).get("unifiedWindows") or {}).get("five_hour") or {}
    if not win and (info or {}).get("rateLimitType") == "five_hour":
        win = {k: info.get(k) for k in ("utilization", "resetsAt", "status")}
    return win if win.get("resetsAt") else {}


# --- Observing quota events --------------------------------------------------------------------

def observe_gemini(data: dict) -> list[str]:
    """Observe Gemini quota status and return notes to send (if any)."""
    if "response" in data or "groups" in data or "command" in data:
        data = parse_gemini_quota_summary(data) or {}
    g5h = data.get("gemini_5h") or {}
    if not g5h or (g5h.get("remaining") is None and g5h.get("utilization") is None and not g5h.get("resets_at")):
        return []
    window = int(float(g5h.get("resets_at") or 0.0))
    util = float(g5h.get("utilization") or 0.0)
    rem = float(g5h["remaining"] if g5h.get("remaining") is not None else max(0.0, 1.0 - util))
    now = time.time()
    gwk = data.get("gemini_weekly") or {}
    w_rem = gwk.get("remaining")
    w_reset = float(gwk.get("resets_at") or 0.0)
    s = _load()
    gem = s.get("gemini") or {}
    from . import accounts
    store = accounts.load_store()
    active = (store.get("accounts") or {}).get(accounts._norm_email(store.get("active_email"))) or {}
    weekly_hit_before = bool(w_reset > now and gem.get("hit") == int(w_reset)) or accounts._hit_this_week(active, data, now)
    # used up, or the trickle refill after a weekly hit in this same week, not a reset (ticket 0f7d5ebb)
    weekly_rejected = bool(gwk and w_rem is not None and (not w_reset or w_reset > now) and (
        float(w_rem) <= 0.0 or (weekly_hit_before and float(w_rem) < GEMINI_WEEKLY_RESUME_AT)))
    rejected = g5h.get("status") == "rejected" or rem <= 0.0 or weekly_rejected
    hit_window = int(w_reset) if (weekly_rejected and w_reset > now) else window
    if not rejected and window > now and gem.get("hit") == window and rem < GEMINI_RESUME_AT:
        rejected = True     # the trickle refill after a hit in this same window, not a reset (ticket afbdc95d)
    gem.update(window=window, util=util, remaining=rem, seen_at=now, allowed=not rejected,
               limited_by=("weekly" if weekly_rejected else "5h") if rejected else "")
    if "gemini_weekly" in data:
        gem.update(weekly_remaining=gwk.get("remaining"), weekly_resets_at=gwk.get("resets_at"))

    in_fallback = accounts.is_claude_fallback(JARVIS_ENGINE)

    notes = []
    if not rejected and float(gem.get("reset_due") or 0) > now:
        gem["reset_due"] = now          # reset early: "work goes on" now

    hit_key = hit_window or -1
    if rejected and gem.get("hit") != hit_key:
        gem.update(hit=hit_key, warned=hit_key, hit_kind="weekly" if weekly_rejected else "5h")
        if hit_window:
            gem["reset_due"] = hit_window
        if not in_fallback:
            kind_label = "weekly" if weekly_rejected else "5-hour"
            when = f"after {_at(hit_window)}" if hit_window else "soon"
            notes.append(f"⛔ The Gemini {kind_label} limit is used up. Workers pause and carry on by themselves {when}.")
    elif not rejected and util >= WARN_AT and window and gem.get("warned") != window and gem.get("hit") != window:
        gem["warned"] = window
        if not in_fallback:
            notes.append(f"⚠️ Gemini's 5-hour usage is at {util:.0%}. It resets at {_at(window)}.")

    s["gemini"] = gem
    if not in_fallback or not s.get("window"):
        # top-level reset_due stays Claude's own: Gemini's lives in gem only, so a Claude reading
        # never mistakes Gemini's pending reset for its own ("Claude limit has reset", ticket afbdc95d)
        s.update(engine="antigravity", window=window, util=util, remaining=rem, seen_at=now, allowed=not rejected)
        if "hit" in gem:
            s["hit"] = gem["hit"]
        if "warned" in gem:
            s["warned"] = gem["warned"]

    _save(s)
    for n in notes:
        log.info("gemini usage note: %s", n)
    return notes


def reset_for_account_switch(email: str = "", quota: dict | None = None) -> None:
    """Clear old hit/warn state after switching to a different account, optionally seeding new quota."""
    s = _load()
    for key in ("hit", "warned", "window", "util", "remaining"):
        s.pop(key, None)
    s["engine"] = "antigravity"
    s["allowed"] = True
    gem = s.get("gemini") or {}
    for key in ("hit", "hit_kind", "limited_by", "reset_due", "window", "util", "remaining", "weekly_remaining", "weekly_resets_at"):
        gem.pop(key, None)
    gem["allowed"] = True
    if email:
        gem["account_email"] = email
    s["gemini"] = gem
    _save(s)
    if quota:
        observe_gemini(quota)


def observe(info: dict) -> list[str]:
    """Notes to send now for this rate_limit_info (usually none)."""
    if not isinstance(info, dict):
        return []
    if "gemini_5h" in info or "groups" in info or "response" in info:
        return observe_gemini(info)

    win = five_hour(info)
    if not win:
        return []
    window = int(float(win["resetsAt"]))
    util = float(win.get("utilization") or 0)
    rejected = win.get("status") == "rejected" or (info.get("status") == "rejected" and info.get("rateLimitType") == "five_hour")
    s, notes = _load(), []
    now = time.time()
    s.update(window=window, util=util, seen_at=now, allowed=not rejected, engine="claude")
    week = ((info.get("unifiedWindows") or {}).get("seven_day") or {})
    if week.get("resetsAt") and week.get("utilization") is not None:
        s.update(week_util=float(week["utilization"]), week_resets=float(week["resetsAt"]), week_seen_at=now)
    if not rejected and float(s.get("reset_due") or 0) > now:
        s["reset_due"] = now          # reset early (e.g. Sanjar reset it): "work goes on" now, not at the old time
    if rejected and s.get("hit") != window:
        s.update(hit=window, warned=window, reset_due=window)
        notes.append(f"⛔ The Claude 5-hour limit is used up. Workers pause and carry on by themselves after {_at(window)}.")
    elif not rejected and util >= WARN_AT and s.get("warned") != window and s.get("hit") != window:
        s["warned"] = window
        from . import accounts
        if not (0 < PAUSE_AT <= util and accounts.active_engine(JARVIS_ENGINE) == "claude"):
            # at PAUSE_AT the runner pauses the workers and says so itself (ticket b9f896e7)
            notes.append(f"⚠️ Claude's 5-hour usage is at {util:.0%}. It resets at {_at(window)}.")
    _save(s)
    for n in notes:
        log.info("usage note: %s", n)
    return notes


def check_reset(now: float | None = None) -> list[str]:
    """After a hit: once its reset time has passed, one note that work goes on."""
    now = time.time() if now is None else now
    s = _load()
    notes = []

    # Check top-level / Claude reset
    due = s.get("reset_due")         # only ever set by a Claude hit (observe)
    if due and now >= due:
        s.pop("reset_due", None)
        notes.append("✅ The Claude 5-hour limit has reset. Workers are running again.")

    # Check Gemini-specific reset
    gem = s.get("gemini") or {}
    gdue = gem.get("reset_due")
    if gdue and now >= gdue:
        gem.pop("reset_due", None)
        s["gemini"] = gem
        kind = "weekly" if gem.get("hit_kind") == "weekly" else "5-hour"
        msg = f"✅ The Gemini {kind} limit has reset. Workers are running again."
        if msg not in notes:
            notes.append(msg)

    if notes:
        _save(s)
    return notes


sender: Callable[[str], Awaitable] | None = None      # set by jarvis.py: straight to Sanjar (Telegram + app)


def _schedule_notes(notes: list[str]) -> None:
    if not notes or not sender:
        return
    try:
        loop = asyncio.get_running_loop()
        for n in notes:
            loop.create_task(sender(n))
        return
    except RuntimeError:
        pass
    if _loop is not None and not _loop.is_closed():
        for n in notes:
            asyncio.run_coroutine_threadsafe(sender(n), _loop)


async def _send(notes: list[str]) -> None:
    capture_loop()
    for n in notes:
        if sender:
            try:
                await sender(n)
            except Exception:
                log.exception("couldn't send a usage note")


async def report(info: dict) -> None:
    """observe() and send what it says."""
    await _send(observe(info))


async def report_gemini(data: dict) -> None:
    """observe_gemini() and send what it says."""
    await _send(observe_gemini(data))


async def report_reset() -> None:
    await _send(check_reset())


def allowed_since(ts: float) -> bool:
    """A reading taken after `ts` says model takes work again (ticket 59f4e775: the limit was reset early)."""
    from . import accounts
    s = _load()
    eff = accounts.active_engine(JARVIS_ENGINE)
    if eff == "antigravity":
        gem = s.get("gemini") or {}
        if gem.get("allowed") is True and float(gem.get("seen_at") or 0) > ts:
            return True
        return s.get("allowed") is True and float(s.get("seen_at") or 0) > ts
    return s.get("engine") != "antigravity" and s.get("allowed") is True and float(s.get("seen_at") or 0) > ts


PROBE_CMD = ["claude", "-p", "Reply with the single word: ok", "--model", "haiku", "--output-format", "stream-json",
             "--verbose", "--tools", "", "--setting-sources", "", "--no-session-persistence"]


async def probe(timeout: float = 90) -> bool:
    """One tiny check, only to read the live 5-hour window. While the runner holds
    work for the limit nothing else may call the model, so without this an early reset would go unnoticed."""
    from . import accounts
    if accounts.active_engine(JARVIS_ENGINE) == "antigravity":
        if accounts.active_email():
            quota = await accounts.probe_current_quota(timeout=min(timeout, 25.0))
            if quota:
                await report_gemini(quota)
                return True
        quota = await asyncio.to_thread(fetch_gemini_quota)
        if quota:
            await report_gemini(quota)
            return True
        # If fetch_gemini_quota is None (e.g. running in test), fall through to mockable PROBE_CMD
    try:
        proc = await asyncio.create_subprocess_exec(*PROBE_CMD, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except Exception as e:
        log.warning("usage probe failed: %r", e)
        with contextlib.suppress(Exception):
            proc.kill()
        return False
    got = False
    for line in out.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") == "rate_limit_event":
            await report(e.get("rate_limit_info") or {})
            got = True
    return got


def recently_hit(window_s: float = 6 * 3600) -> bool:
    """He was already told the 5-hour limit is used up (so the runner's own pause note isn't sent again)."""
    from . import accounts
    s = _load()
    if accounts.is_claude_fallback(JARVIS_ENGINE):
        return s.get("engine") == "claude" and bool(s.get("hit")) and s["hit"] > time.time() - window_s
    gem = s.get("gemini") or {}
    if gem.get("hit") and gem["hit"] > time.time() - window_s:
        return True
    return bool(s.get("hit")) and s["hit"] > time.time() - window_s


def status_line(engine: str = "", force: bool = False) -> str:
    """For get_status: the last reading of the 5-hour window."""
    from . import accounts
    s = _load()
    eff = accounts.active_engine(JARVIS_ENGINE)
    if engine:
        target_engine = engine.lower()
    elif accounts.is_claude_fallback(JARVIS_ENGINE):
        target_engine = "claude"
    else:
        target_engine = (s.get("engine") or eff).lower()

    if target_engine in ("antigravity", "gemini"):
        refresh_gemini_quota(force=force)
        s = _load()
        gem = s.get("gemini") or {}
        win = gem.get("window") or s.get("window") or 0
        if not win and gem.get("remaining") is None:
            return ""
        if win and time.time() > win:
            return "Gemini 5-hour usage: the last window has reset."
        util = float(gem["util"] if gem.get("util") is not None else s.get("util") or 0.0)
        seen = gem.get("seen_at") or s.get("seen_at", 0)
        if not win:
            return f"Gemini 5-hour usage: {util:.0%} (read {_at(seen)})."
        return f"Gemini 5-hour usage: {util:.0%} (read {_at(seen)}), resets at {_at(win)}."

    if not s.get("window") or s.get("engine") == "antigravity":
        return ""
    if time.time() > s["window"]:
        return "Claude 5-hour usage: the last window has reset."
    return f"Claude 5-hour usage: {float(s.get('util') or 0):.0%} (read {_at(s.get('seen_at', 0))}), resets at {_at(s['window'])}."


def gemini_is_stale(gem: dict, now: float | None = None) -> bool:
    """Returns True if Gemini quota cache is missing, window has reset, or seen_at is older than TTL."""
    if not gem or "seen_at" not in gem or gem.get("remaining") is None:
        return True
    now = time.time() if now is None else now
    win = float(gem.get("window") or 0)
    seen = float(gem.get("seen_at") or 0)
    if win and now > win:
        return True
    if now - seen >= GEMINI_CACHE_TTL:
        return True
    return False


def refresh_gemini_quota(force: bool = False) -> dict | None:
    """Refreshes Gemini quota from the daemon or CLI if stale or forced, updating state and notifying if needed."""
    global _last_gemini_fail
    now = time.time()
    s = _load()
    gem = s.get("gemini") or {}

    if not force and not gemini_is_stale(gem, now=now):
        return gem

    if not force and _last_gemini_fail and (now - _last_gemini_fail < min(GEMINI_CACHE_TTL, 10)):
        return gem or None

    if not _gemini_lock.acquire(blocking=force):
        return gem or None
    try:
        now = time.time()
        s = _load()
        gem = s.get("gemini") or {}
        if not force and not gemini_is_stale(gem, now=now):
            return gem
        if not force and _last_gemini_fail and (now - _last_gemini_fail < min(GEMINI_CACHE_TTL, 10)):
            return gem or None

        quota = fetch_gemini_quota()
        if quota:
            _last_gemini_fail = 0.0
            notes = observe_gemini(quota)
            _schedule_notes(notes)
            s = _load()
            return s.get("gemini") or {}
        _last_gemini_fail = now
        return gem or None
    finally:
        _gemini_lock.release()


def engine_models(engine: str) -> dict[str, str]:
    """Return configured brain and worker model IDs plus readable labels for an engine."""
    if (engine or "").strip().lower() == "antigravity":
        brain = AGY_BRAIN_MODEL
        worker = AGY_WORKER_MODEL
    else:
        brain = CLAUDE_BRAIN_MODEL
        worker = CLAUDE_BRAIN_MODEL
    return {
        "brain_model": brain,
        "brain_model_label": format_model_name(brain),
        "worker_model": worker,
        "worker_model_label": format_model_name(worker),
    }


def current_status(force: bool = False) -> dict:
    """Returns structured limit data for the app and API."""
    from . import accounts
    eff = accounts.active_engine(JARVIS_ENGINE)
    if eff == "antigravity" or accounts.configured_engine(JARVIS_ENGINE) == "antigravity" or accounts.active_email() or force:
        refresh_gemini_quota(force=force)

    s = _load()
    gem = s.get("gemini") or {}
    agy_email = accounts.active_email()
    claude_acct = accounts.claude_account_info()
    claude_email = claude_acct.get("email", "")
    claude_org = claude_acct.get("org", "")
    active_acct = claude_email if eff == "claude" else agy_email
    active_models = engine_models(eff)
    agy_models = engine_models("antigravity")
    claude_models = engine_models("claude")

    res: dict = {
        "engine": eff,
        "configured_engine": accounts.configured_engine(JARVIS_ENGINE),
        "manual_engine": accounts.manual_engine(),
        "fallback": accounts.is_claude_fallback(JARVIS_ENGINE),
        "fallback_info": accounts.fallback_info(),
        "active_model": active_models["brain_model"],
        "active_model_label": active_models["brain_model_label"],
        "brain_model": active_models["brain_model"],
        "brain_model_label": active_models["brain_model_label"],
        "worker_model": active_models["worker_model"],
        "worker_model_label": active_models["worker_model_label"],
        "models": {"antigravity": agy_models, "claude": claude_models},
    }
    if active_acct:
        res["active_account"] = active_acct
    if agy_email:
        res["antigravity_account"] = agy_email
        res["account_count"] = len(accounts.list_emails())
    if claude_email:
        res["claude_account"] = claude_email
    if claude_org:
        res["claude_org"] = claude_org
    if gem.get("window") or gem.get("remaining") is not None:
        now = time.time()
        win = gem.get("window") or 0
        rem = float(gem["remaining"] if gem.get("remaining") is not None else max(0.0, 1.0 - float(gem.get("util") or 0.0)))
        util = float(gem["util"] if gem.get("util") is not None else max(0.0, 1.0 - rem))
        status_str = (
            "Not started" if not win
            else (f"{rem:.0%} remaining · resets at {_at(win)}" if now < win else "Reset")
        )
        res["gemini"] = {
            "util": util,
            "remaining": rem,
            "resets_at": win,
            "resets_at_str": _at(win) if win else "",
            "status": status_str,
            "weekly_remaining": gem.get("weekly_remaining"),
            "weekly_resets_at": gem.get("weekly_resets_at"),
            # can't be used right now although the 5-hour bucket has room: "5h" or "weekly" (ticket 0f7d5ebb)
            "limited_by": "" if gem.get("allowed", True) else (gem.get("limited_by") or "5h"),
            "seen_at": gem.get("seen_at", 0),
            "model": agy_models["worker_model"],
            "model_label": agy_models["worker_model_label"],
            **({"account": agy_email} if agy_email else {}),
        }
        if gem.get("weekly_resets_at"):
            res["gemini"]["weekly_resets_str"] = _day(float(gem["weekly_resets_at"]))
    live = claude_usage(wait=force)
    if live:
        five, week = live["five_hour"], live.get("seven_day") or {}
        win, util = five["resets_at"], five["util"]
        res["claude"] = {
            "util": util,
            "remaining": max(0.0, 1.0 - util),
            "resets_at": win,
            "resets_at_str": _at(win) if win else "",
            "status": f"{util:.0%} used · resets at {_at(win)}" if win else "Not started",
            "seen_at": live["seen_at"],
            "live": True,
            "model": claude_models["worker_model"],
            "model_label": claude_models["worker_model_label"],
            **({"account": claude_email} if claude_email else {}),
            **({"org": claude_org} if claude_org else {}),
        }
        if week:
            res["claude"].update(weekly_remaining=max(0.0, 1.0 - week["util"]), weekly_resets_at=week["resets_at"],
                                 weekly_resets_str=_day(week["resets_at"]) if week["resets_at"] else "")
    elif s.get("window") and (eff != "antigravity" or s.get("engine") == "claude"):
        win = s["window"]
        util = float(s.get("util") or 0.0)
        res["claude"] = {
            "util": util,
            "remaining": max(0.0, 1.0 - util),
            "resets_at": win,
            "resets_at_str": _at(win),
            "status": f"{util:.0%} used · resets at {_at(win)}" if time.time() < win else "Reset",
            "seen_at": s.get("seen_at", 0),
            "model": claude_models["worker_model"],
            "model_label": claude_models["worker_model_label"],
            **({"account": claude_email} if claude_email else {}),
            **({"org": claude_org} if claude_org else {}),
        }
        if float(s.get("week_resets") or 0) > time.time():
            res["claude"].update(weekly_remaining=max(0.0, 1.0 - float(s.get("week_util") or 0)),
                                 weekly_resets_at=s["week_resets"], weekly_resets_str=_day(float(s["week_resets"])))
    pause = s.get("claude_pause") or {}
    if pause and "claude" in res:
        res["claude"]["paused"] = {"kind": pause.get("kind", ""), "util": pause.get("util", 0.0),
                                   "until": pause.get("until", 0.0),
                                   "until_str": _day(float(pause["until"])) if pause.get("until") else "",
                                   "at": PAUSE_AT}
    return res


def limit_summary(force: bool = False) -> str:
    """A short one-line string for app waiting text or headers."""
    stat = current_status(force=force)
    if "gemini" in stat and stat.get("engine") == "antigravity":
        g = stat["gemini"]
        return f"Gemini 5h: {g['remaining']:.0%} remaining" + (f" · resets {g['resets_at_str']}" if g["resets_at_str"] else "")
    if "claude" in stat:
        c = stat["claude"]
        return f"Claude 5h: {c['util']:.0%} used" + (f" · resets {c['resets_at_str']}" if c["resets_at_str"] else "")
    return ""
