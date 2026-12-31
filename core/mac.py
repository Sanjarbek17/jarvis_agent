"""Mac worker: a Claude Code session that does things on the Mac itself for Sanjar — apps,
settings, files, AppleScript, and the mouse and keyboard (scripts/mac.py) for apps that can't
be scripted. One job at a time; it keeps one session, so "now close it" knows what "it" is.

The brain hands jobs over with the mac_task tool. A quick job's result goes straight back to
the brain; a slow one keeps running and its result comes later via `notify`.
"""
import asyncio
import contextlib
import json
import logging
import os
import signal
import time
from pathlib import Path
from typing import Awaitable, Callable

from .config import AGY_CLI, AGY_WORKER_MODEL, HERE, INBOX, JARVIS_ENGINE, LOGS, MAC_NEVER_DO, SHOTS, STATE
from . import accounts, hands, hookset, logmask, usagewatch
from .brain import BRAIN_MODEL
from .runner import NEEDS_ME, progress_text

log = logging.getLogger("jarvis.mac")
SESSION = STATE / "mac_session.json"
WORKDIR = STATE / "mac"
WORKDIR.mkdir(exist_ok=True)
PY = HERE / ".venv/bin/python"
MAC_SESSION_MAX_USES = 10
MAC_SESSION_MAX_AGE = 6 * 3600
MAC_STALL_SECONDS = 25 * 60
TOUCHED = "Stopped: you used the Mac, so I let go of it at once. The task isn't finished and won't continue by itself; tell me if you want it done again."

# notify(task, text, photos, question) — a job that finished after mac_task stopped waiting
Notify = Callable[[str, str, list[Path], bool], Awaitable[None]]


def _prompt(task: str, words: str, shots: Path) -> str:
    return f"""Mac task from Sanjar (via Jarvis): {task}
His words: "{words}"

You are Jarvis's hands on Sanjar's MacBook (user {Path.home().name}, home {Path.home()}). He's
usually away from it and drives it by phone, so do the task yourself, start to finish.
How to get things done, in this order of preference:
1. shell commands, `open -a "<App>"`, `osascript` (AppleScript / JXA: apps, windows, volume,
   music, notifications, System Events), `defaults`, `shortcuts run "<name>"`
2. for things only the screen can do (an app with no scripting, a button, a dialog), look and act:
     {PY} {HERE / "scripts/mac.py"} shot           -> prints a PNG path; open it with Read to see the screen
     {PY} {HERE / "scripts/mac.py"} click X Y      (also: --right / --double, move, drag, scroll, type, key)
   Coordinates are the pixels of that screenshot. Take a new shot after each step to check it worked.
   If it says Accessibility / Screen Recording isn't allowed, stop and tell Sanjar (run `mac.py check`).
- Commands that may trigger a macOS permission prompt (~/Documents, ~/Desktop, ~/Downloads, Photos,
  Contacts...) can hang forever: always wrap them as `timeout 20 <command>`. If one times out, take
  a shot: if a dialog is asking, you may click Allow on it for this task.
- Every page you open in his Chrome goes through {PY} {HERE / "scripts/real_chrome.py"} open <url>
  [--profile "Profile 4"] (a new window; a raw `open <url>` is blocked). One you open only to do a step or look
  something up: `real_chrome.py close --window <id>` when you're done (also closed after 30 min). One he asked to
  see: add --keep, then it stays until he closes it. Never pile up tabs (tickets 3a61de45, 81332fee).
- Never copy his Chrome profile's cookies, Login Data or Local State into another browser or folder: Google then
  signs him out of all his accounts (ticket c09280c2). Work in his real Chrome instead.
- The moment Sanjar touches the mouse, trackpad or keyboard, this task is stopped: every click asks first
  (core/hands.py). Never work around a "STOPPED" or "NOT DONE" answer from a tool.
- Save a screenshot of the end result as a PNG in {shots}/ when it's something visible.
- Telegram on the Mac holds several accounts (Sanjar's main one, his second one, and Jarvis's own): switch with
  the account button at the bottom. To find a chat, message or file someone sent, check EVERY account and EVERY
  contact the search shows for that name (two contacts can share a name), and the chat's shared media (Files tab),
  before saying it isn't there; then say exactly which accounts and chats you checked. For Jarvis's own account,
  Jarvis already has it: files people sent there are saved under {INBOX}/people/<their id>/ (ticket 8d867330).
- To send Sanjar a file, run: {PY} {HERE / "scripts/send_file.py"} <file> "<caption>"

{MAC_NEVER_DO}
- If it would do something on that list, or you can't continue without a decision from him,
  stop and make the LAST line of your final message: {NEEDS_ME} <one short question>
  (he answers and the next task says what he decided).

Finish with 1-3 plain sentences meant for him: what you did and what he should know."""


class MacWorker:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.proc: asyncio.subprocess.Process | None = None
        self.current = ""          # task being done
        self.log_path: Path | None = None
        self.hands = ""            # its core/hands.py session

    async def _stop_when_touched(self) -> None:
        """He touched the Mac: the control has already stopped (core/hands.py); the task ends with it."""
        while not hands.stopped(self.hands):
            await asyncio.sleep(0.2)
        self.stop()

    def _load_sessions(self) -> dict:
        try:
            data = json.loads(SESSION.read_text())
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _session(self, engine: str = "") -> str:
        data = self._load_sessions()
        eng = (engine or accounts.active_engine(JARVIS_ENGINE)).lower()
        uses = int(data.get(f"{eng}_uses") or 0)
        ts = float(data.get(f"{eng}_ts") or 0.0)
        if uses >= MAC_SESSION_MAX_USES or (ts and time.time() - ts >= MAC_SESSION_MAX_AGE):
            return ""
        if sid := data.get(eng):
            return str(sid)
        return str(data.get("id") or "") if eng == JARVIS_ENGINE else ""

    def _save_session(self, engine: str, sid: str) -> None:
        if not sid:
            return
        data = self._load_sessions()
        if data.get(engine) == sid and f"{engine}_ts" in data:
            return
        prev = str(data.get(engine) or "")
        data[engine] = sid
        if prev != sid:
            data[f"{engine}_uses"] = 0
        data[f"{engine}_ts"] = time.time()
        if engine == JARVIS_ENGINE:
            data["id"] = sid
        SESSION.write_text(json.dumps(data))

    def _bump_session_use(self, engine: str) -> None:
        data = self._load_sessions()
        if not data.get(engine):
            return
        data[f"{engine}_uses"] = int(data.get(f"{engine}_uses") or 0) + 1
        data[f"{engine}_ts"] = time.time()
        SESSION.write_text(json.dumps(data))

    async def run(self, task: str, words: str, app_chat: str = "") -> tuple[str, list[Path], bool]:
        """Do one task (waits for the one before it). Returns (text for Sanjar, photos, is_question)."""
        async with self.lock:
            stamp = time.strftime("%Y%m%d%H%M%S")
            shots = SHOTS / f"mac-{stamp}"
            shots.mkdir(exist_ok=True)
            self.current, self.log_path = task, LOGS / f"mac-{stamp}.jsonl"
            log.info("mac task: %s", task)
            result, is_error = "", False
            for attempt in (0, 1):
                result, is_error = "", False
                run_engine = accounts.active_engine(JARVIS_ENGINE)
                if run_engine == "antigravity":
                    cmd = [
                        AGY_CLI, "-p", _prompt(task, words, shots), "--model", AGY_WORKER_MODEL,
                        "--output-format", "stream-json", "--dangerously-skip-permissions",
                        "--add-dir", str(Path.home()),
                    ]
                    if session := self._session("antigravity"):
                        cmd += ["--conversation", session]
                else:
                    cmd = ["claude", "-p", _prompt(task, words, shots), "--model", BRAIN_MODEL,
                           "--settings", hookset.SETTINGS,
                           "--setting-sources", "", "--strict-mcp-config",
                           "--output-format", "stream-json", "--verbose", "--permission-mode", "bypassPermissions",
                           "--add-dir", str(Path.home()),
                           "--disallowedTools", "Bash(sudo:*)", "Bash(rm -rf /:*)", "Bash(rm -rf ~:*)",
                           "Bash(diskutil erase:*)", "Bash(csrutil:*)"]
                    if session := self._session("claude"):
                        cmd += ["--resume", session]
                guard, self.hands = None, ""
                mac_email = accounts.active_email() if run_engine == "antigravity" else ""
                try:
                    with self.log_path.open("a" if attempt else "w") as logfile:
                        self.proc = await asyncio.create_subprocess_exec(
                            *cmd, cwd=WORKDIR, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.STDOUT, limit=50_000_000,
                            env=(env := {**hands.env("mac"), "JARVIS_APP_CHAT": app_chat}),
                            start_new_session=True)
                        self.hands = env.get("JARVIS_HANDS", "mac")
                        guard = asyncio.create_task(self._stop_when_touched())
                        timed_out = False
                        while True:
                            try:
                                line = await asyncio.wait_for(self.proc.stdout.readline(), timeout=MAC_STALL_SECONDS)
                            except asyncio.TimeoutError:
                                timed_out = True
                                mins = max(1, int(round(MAC_STALL_SECONDS / 60)))
                                log.warning("mac task stalled (%s) after %d min; terminating", task, mins)
                                pid = getattr(self.proc, "pid", 0)
                                if pid:
                                    with contextlib.suppress(ProcessLookupError, PermissionError):
                                        os.killpg(pid, signal.SIGTERM)
                                else:
                                    with contextlib.suppress(Exception):
                                        self.proc.terminate()
                                try:
                                    await asyncio.wait_for(self.proc.wait(), timeout=5.0)
                                except asyncio.TimeoutError:
                                    if pid:
                                        with contextlib.suppress(ProcessLookupError, PermissionError):
                                            os.killpg(pid, signal.SIGKILL)
                                is_error = True
                                result = f"Mac task stalled (no output for {mins} min); stopped it."
                                break
                            if not line:
                                break
                            text = logmask.mask(line.decode(errors="replace"))
                            logfile.write(text)
                            logfile.flush()
                            cleaned = text.replace("\x00", "").lstrip("\ufeff").strip()
                            if not cleaned:
                                continue
                            try:
                                event = json.loads(cleaned)
                            except json.JSONDecodeError:
                                continue
                            if not isinstance(event, dict):
                                continue
                            if isinstance(event.get("event"), str):
                                event_type = event.get("event")
                                if event_type == "init":
                                    cid = event.get("conversation_id")
                                    if cid:
                                        self._save_session("antigravity", cid)
                                elif event_type == "result":
                                    res = event.get("result", {})
                                    cid = res.get("conversation_id")
                                    if cid:
                                        self._save_session("antigravity", cid)
                                    result = res.get("response", "") or res.get("error", "")
                                    is_error = res.get("status") != "SUCCESS"
                                continue
                            if event.get("session_id"):
                                self._save_session("claude", event["session_id"])
                            if event.get("type") == "rate_limit_event":
                                await usagewatch.report(event.get("rate_limit_info") or {})
                            if event.get("type") == "result":
                                result, is_error = event.get("result") or "", bool(event.get("is_error"))
                        if not timed_out:
                            await self.proc.wait()
                            self._bump_session_use(run_engine)
                            if self.proc.returncode and not result:
                                is_error, result = True, f"The Mac worker stopped (exit code {self.proc.returncode})."
                except Exception as e:
                    log.exception("mac worker crashed")
                    is_error, result = True, f"The Mac worker crashed: {e}"
                finally:
                    if guard:
                        guard.cancel()
                    self.proc, self.current = None, ""
                if hands.stopped(self.hands) == "touch":
                    log.info("mac task stopped by a touch: %s", task)
                    return TOUCHED, sorted(shots.glob("*.png")), False
                if attempt == 0 and run_engine == "antigravity" and is_error and accounts.LIMIT_TEXT.search(result[-400:]):
                    sw = await accounts.handle_usage_limit(mac_email, reason="mac_quota")
                    if sw.switched:
                        if sw.newly_switched and usagewatch.sender:
                            peers_note = f" (synced to {', '.join(sw.synced_nodes)})" if sw.synced_nodes else ""
                            with contextlib.suppress(Exception):
                                await usagewatch.sender(f"🔄 Usage limit reached on {sw.old_email or 'previous account'}; auto-switched to {sw.new_email}{peers_note}.")
                        continue
                    if sw.fallback_engine == "claude":
                        if sw.fallback_activated and usagewatch.sender:
                            peers_note = f" (synced to {', '.join(sw.synced_nodes)})" if sw.synced_nodes else ""
                            at = usagewatch._day(sw.earliest_reset) if sw.earliest_reset else "reset"
                            with contextlib.suppress(Exception):
                                await usagewatch.sender(
                                    f"🔄 All Antigravity accounts hit their quota limit; falling back to Claude until {at}{peers_note}."
                                )
                        continue
                break
            lines = result.strip().splitlines()
            question = bool(lines) and lines[-1].strip().upper().startswith(NEEDS_ME)
            if question:
                result = "\n".join(lines[:-1] + [lines[-1].split(":", 1)[1].strip()])
            log.info("mac task %s: %s", "failed" if is_error else "needs Sanjar" if question else "done", task)
            return ("Failed: " if is_error else "") + result.strip(), sorted(shots.glob("*.png")), question

    def progress(self) -> str:
        if not self.log_path or not self.log_path.exists():
            return "No Mac task has run yet."
        head = f"Mac task now: {self.current}\n" if self.current else ""
        return head + progress_text(self.log_path, running=bool(self.current))

    def stop(self) -> bool:
        if self.proc and self.proc.returncode is None:
            pid = getattr(self.proc, "pid", 0)
            if pid and hands.IS_MAC:             # every command it started too, detached ones as well
                hands.stop_owner("", pid, wait=False)
            self.proc.terminate()
            return True
        return False

    def forget(self) -> None:
        """Start the next task with a fresh session (no memory of earlier Mac tasks)."""
        SESSION.unlink(missing_ok=True)


async def run_quick(script: str, language: str = "shell", timeout: float = 30) -> str:
    """One shell or AppleScript snippet, for instant things (volume, open an app, lock the screen)."""
    osascript = str(hands.BIN / "osascript") if hands.IS_MAC else "osascript"
    cmd = [osascript, "-e", script] if language.lower() in ("applescript", "osascript") else ["/bin/zsh", "-c", script]
    env = hands.env("run")
    proc = await asyncio.create_subprocess_exec(*cmd, cwd=WORKDIR, stdin=asyncio.subprocess.DEVNULL, env=env, start_new_session=True,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)      # what the snippet started too, not only its shell
        return f"Timed out after {timeout:.0f} s (maybe a macOS permission prompt is waiting); use mac_task instead."
    if hands.stopped(env.get("JARVIS_HANDS", "run")) == "touch":
        return TOUCHED
    text = out.decode(errors="replace").strip()[-3000:]
    return f"exit {proc.returncode}" + (f"\n{text}" if text else "")

