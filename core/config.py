"""Settings shared by every part of Jarvis."""
import json
import logging
import os
import secrets
import shutil
import socket
import sys
from pathlib import Path

from dotenv import load_dotenv

from .paths import ROOT, VAR, under_tests     # everything made while running (not in git); tests get a temporary one

HERE = Path(__file__).parent.parent      # the jarvis folder
IS_MAC = sys.platform == "darwin"
NODE_NAME = (
    os.environ.get("JARVIS_NODE_NAME", "").strip().lower()
    or ("mac" if IS_MAC else socket.gethostname().split(".")[0].split("-")[0].lower())
)
SESSION_NAME = os.environ.get("JARVIS_SESSION_NAME", "").strip() or (
    "jarvis" if NODE_NAME == "mac" else f"jarvis_{NODE_NAME}"
)
SESSION = VAR / SESSION_NAME             # Telegram login of this host's Jarvis account (.session)
load_dotenv(ROOT / ".env")

# IPv6 to Google here takes 1-10 s and times out the Gemini handshake; IPv4 takes 0.1 s
_getaddrinfo = socket.getaddrinfo
socket.getaddrinfo = lambda host, port, family=0, *a, **kw: _getaddrinfo(host, port, socket.AF_INET, *a, **kw)

OWNER_ID = int(os.environ["OWNER_ID"])
TG_API_ID = int(os.environ["TG_API_ID"])
TG_API_HASH = os.environ["TG_API_HASH"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
NOTION_TOKEN = os.environ["NOTION_TOKEN"]

PROJECTS_URL = "https://app.notion.com/p/39bb8d1c364a814486faef3db95d72e5"   # Notion "Projects" page

DEV = Path.home() / "dev"
PROJECTS_FILE = Path(os.environ.get("JARVIS_PROJECTS_FILE") or HERE / "config" / "projects.json")   # override: hermetic tests
PROJECTS_EXAMPLE = HERE / "config" / "projects.json.example"
RULES_FILE = HERE / "config" / "rules.md"   # Sanjar's standing rules, read live by workers and the brain
RULES_EXAMPLE = HERE / "config" / "rules.md.example"
PROJECTS: dict[str, dict] = {}   # updated in place by reload_projects(), so imports of it stay live
_projects = {"mtime": 0.0, "version": 0}


def reload_projects() -> bool:
    """Re-read projects.json if it changed on disk (a cheap stat otherwise), so a new project,
    board or folder works without restarting Jarvis. True if the list changed."""
    target_file = PROJECTS_FILE if PROJECTS_FILE.exists() else PROJECTS_EXAMPLE
    try:
        mtime = target_file.stat().st_mtime
        if mtime == _projects["mtime"]:
            return False
        data = json.loads(target_file.read_text())
    except (OSError, json.JSONDecodeError) as e:   # half-saved edit: keep the old list, retry next time
        logging.getLogger("jarvis.config").warning("can't read %s: %r", target_file.name, e)
        return False
    _projects["mtime"] = mtime
    if data == PROJECTS:
        return False
    PROJECTS.clear()
    PROJECTS.update(data)
    _projects["version"] += 1
    return True


def projects_version() -> int:
    """Goes up each time the project list changes (the brain restarts itself when it does)."""
    reload_projects()
    return _projects["version"]


reload_projects()

STATE = VAR / "state"            # per-project Claude sessions, etc.
SHOTS = VAR / "shots"            # screenshots to send to me
LOGS = VAR / "logs"
CALLS = STATE / "calls"          # call transcripts
INBOX = STATE / "inbox"          # files Sanjar sends in the Telegram chat, saved for the brain to read
for d in (STATE, SHOTS, LOGS, INBOX):
    d.mkdir(exist_ok=True)

# voice
TRANSCRIBE_MODEL = "gemini-3.5-transcribe-live"
# Without hints the model guesses the language per sentence and turns Uzbek speech into Hindi,
# Turkish or Chinese text (seen in the Taxi loyiha call, 2026-10-29), which also hid "Jarvis".
TRANSCRIBE_LANGUAGES = ["uz-UZ", "ru-RU", "en-US"]
TRANSCRIBE_VOCAB = ["Jarvis", "Джарвис"]
TTS_MODEL = "gemini-3.8-live"      # Live model used as a reader: no daily limit on the free plan
TTS_VOICE = "Charon"
CALL_RATE = 48000                 # Telegram call audio, mono s16le

# Jarvis calling me by itself
# Sanjar, 2026-10-28: "never call me". Jarvis never phones him; he gets text only. He can still
# call Jarvis, and Jarvis can still call other people for him (call_contact).
CALL_SANJAR = False

# Sanjar, 2026-10-29: "you only watch taxi loyiha group". Jarvis ignores every other group (no
# listening, replies, meeting alerts or joining voice chats). Title is a fallback in case Telegram
# turns the group into a supergroup, which changes its id.
WATCHED_GROUP_IDS = {-5521286080}
WATCHED_GROUP_TITLES = {"taxi loyiha"}


def watched_group(chat_id: int, title: str = "") -> bool:
    return chat_id in WATCHED_GROUP_IDS or title.strip().lower() in WATCHED_GROUP_TITLES
# Sanjar, 2026-11-06: found apartments go to the Flatmates group and members' apartment questions get answers
# (core/flatmates.py). Apartments only: no voice chats or meeting alerts, so it isn't in WATCHED_GROUP_IDS.
FLATMATES_GROUP_ID = -1004352387104
FLATMATES_TOPIC = "new flat options"
FLATMATES_VIEW = Path.home() / "dev/side_project/projects/apartment_search/data/group_view.json"
DAILY_CALL_AT = (20, 0)           # daily summary call, Mac local time
SOFT_SKILLS_REMINDER_AT = (16, 0) # daily Telegram nudge to continue soft skills, Mac local time
QUIET_HOURS = (23, 8)             # no calls from 23:00 to 08:00, Telegram only
CALL_COOLDOWN = 10 * 60           # at most one automatic call per 10 minutes

# tools server for the Claude/Antigravity brain
TOOLS_PORT = 8775
TOOLS_KEY = secrets.token_urlsafe(32)     # new each start; only Jarvis's own brains are given it

# engine selection: "antigravity" (agy / Gemini) or "claude"
JARVIS_ENGINE = os.environ.get("JARVIS_ENGINE", "antigravity").lower()
AGY_CLI = os.environ.get("AGY_CLI", shutil.which("agy") or str(Path.home() / ".local/bin/agy"))
AGY_BRAIN_MODEL = os.environ.get("AGY_BRAIN_MODEL", "gemini-4-hydrogen-high")
AGY_WORKER_MODEL = os.environ.get("AGY_WORKER_MODEL", "gemini-4-hydrogen-high")
CLAUDE_BRAIN_MODEL = os.environ.get("CLAUDE_BRAIN_MODEL", "claude-opus-5-6")

_MODEL_EFFORTS = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "XHigh", "max": "Max"}
_SPECIAL_MODELS = {
    "gemini-pro-orchestrator": "Orchestrator (Carbon)",
    "gemini-pro-orchestrator-neon": "Orchestrator (Neon)",
    "gemini-pro-orchestrator-argon": "Orchestrator (Argon)",
}


def format_model_name(model_id: str) -> str:
    """Turn a CLI model id like `gemini-4-hydrogen-high` or `claude-opus-5-5` into a readable label."""
    raw = (model_id or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low in _SPECIAL_MODELS:
        return _SPECIAL_MODELS[low]
    parts = low.split("-")
    effort = ""
    if len(parts) >= 2 and parts[-1] in _MODEL_EFFORTS:
        effort = _MODEL_EFFORTS[parts.pop()]
    if parts[0] == "claude" and len(parts) >= 4 and parts[-1].isdigit() and parts[-2].isdigit():
        ver = f"{parts[-2]}.{parts[-1]}"
        name = " ".join(p.capitalize() for p in parts[:-2]) + f" {ver}"
    elif parts[0] in ("claude", "gemini"):
        name = " ".join(p.upper() if p in ("ai", "pro") and len(p) <= 2 else p.capitalize() for p in parts)
    else:
        return raw
    return f"{name} ({effort})" if effort else name

# runner
POLL_SECONDS = 10
# no fixed worker count: core/ramguard.py starts another worker whenever free RAM allows (Sanjar, 2026-11-04)
def never_do(push_main: bool = False, deploy: bool = False, project: str = "") -> str:
    """Build the worker safety rules, lifting `push to main/master` or `deploy to production servers`
    only when explicitly granted for this ticket or project."""
    rules = [
        "delete files outside this project",
        "run `rm -rf` on broad paths",
        "force-push or rewrite git history on shared branches",
    ]
    if not push_main:
        rules.append("push to main/master")
    if not deploy:
        rules.append("deploy to production servers")
    rules.extend(["touch anything involving money or payments", "or change system settings."])
    text = f"Never: {', '.join(rules)}"
    extras = []
    if push_main:
        extras.append(
            "- Sanjar explicitly allowed THIS ticket to push / merge to main (or master). Push or merge only\n"
            "  the changes this ticket is about (e.g. the PRs it names), never force-push, and list exactly\n"
            "  what you pushed or merged (branch, PR numbers, commits) in your summary."
        )
    if deploy:
        scope = f"workers on {project} to deploy its releases" if project else "THIS ticket to deploy"
        extras.append(
            f"- Sanjar's going-live rule allows {scope} to production servers. Follow the project's\n"
            "  deploy skill/scripts (run dry-run/checks first where available) only after the work is tested, never deploy\n"
            "  unrelated projects, never touch payments or delete real data (always Sanjar's call),\n"
            "  and list the exact deployed tag/commit, servers, and health check in your summary."
        )
    return "\n".join([text, *extras])


NEVER_DO = never_do()
# the same rules for a ticket Sanjar allowed to push to main (see grants.py)
NEVER_DO_MAIN_OK = never_do(push_main=True)

NOT_DONE = "NOT DONE:"      # last line of a worker/tool answer when an item is unmet; the one source of this marker


def rules_text() -> str:
    """Sanjar's standing rules (config/rules.md), read fresh each time so edits apply at once."""
    target_file = RULES_FILE if RULES_FILE.exists() else RULES_EXAMPLE
    try:
        return target_file.read_text().strip()
    except OSError:
        return ""


ADHD_SKILL = HERE / "skills" / "i-have-adhd" / "SKILL.md"


def adhd_text() -> str:
    """The "I have ADHD" skill (skills/i-have-adhd), for every result / event message to Sanjar."""
    try:
        body = ADHD_SKILL.read_text().split("---", 2)[-1].strip()
    except OSError:
        return ""
    return ("HOW TO WRITE EVERY RESULT / EVENT MESSAGE TO SANJAR (his rule, 2026-12-26: the skill below is "
            "always on, no need to invoke it; where it conflicts with a format rule above or below, "
            "that format wins and you keep the shape: next action clear, state restated, wins visible, "
            "one concrete next step, no long lists):\n" + body)


def adhd_main_text() -> str:
    """The same skill as the MAIN style instruction for everything Jarvis says to Sanjar
    (Telegram, app chats, result/event messages); goes near the top of Jarvis's own prompt."""
    try:
        body = ADHD_SKILL.read_text().split("---", 2)[-1].strip()
    except OSError:
        return ""
    return ("MAIN STYLE FOR EVERYTHING YOU SAY TO SANJAR (his rule, 2026-12-26: \"make the ADHD skill the main "
            "instruction when talking to me; when talking to workers you do you\"). It is always on, no need "
            "to invoke it. It applies to every reply to him: Telegram, the Jarvis app and website chats, and "
            "result/event messages, including worker reports you pass on. Where it conflicts with any other "
            "format or style rule below (length, bullets, bold, persona flourishes, \"report like an aide\"), "
            "THIS wins. Only safety, secrets and permission rules, and the butler persona (calm, polite, "
            "\"sir\", dry wit), stay above or alongside it: keep the persona voice inside this shape. "
            "On a phone call keep it speech-friendly: lead with the action or answer in the first sentence, "
            "one step at a time, no lists, numbers spoken as words, end with the one next thing. Text you "
            "write for workers (tickets, worker prompts) need not follow it.\n\n" + body)


# how workers hand off finished code: into each project's `dev` branch, never main without a grant
GIT_FLOW = """When your ticket changes code in a git repo:
- Do the work on your own branch, not directly on `dev` or main. When it's finished and its tests
  pass, merge your branch into the project's `dev` branch yourself and push `dev` if the repo has a
  remote — no need to ask. Create `dev` from the default branch (main/master) if it doesn't exist.
  Once your branch is merged into `dev` (and pushed), delete your branch locally (`git branch -d <branch>`)
  and on the remote if you pushed it (`git push origin --delete <branch>`).
- Never ask Sanjar before merging into `dev`, and never wait for someone else to merge into `dev`:
  if your next step needs something in `dev`, merge it yourself and carry on.
- `dev` is where finished work collects so Sanjar can test it all together. Never touch main/master
  (no commits, merges or pushes) unless THIS ticket was explicitly allowed to, and don't ask him
  about main for a single ticket. Only if your ticket finishes a whole build or sprint (no open
  tickets left for it on the board) end with NEEDS ME: merge dev into main?
- Never force-push or rewrite history. If merging into `dev` hits a conflict you can't safely resolve,
  leave `dev` untouched, keep your branch, and say so in your summary.
- If you made a git worktree for this ticket, clean it up once your branch is merged into `dev` and
  pushed: from the main checkout (not inside the worktree) run `git worktree remove <path>` (add
  `--force` only if it refuses over the merged work), then delete your now-merged local branch. Never
  remove the main checkout, another ticket's worktree, or one with unmerged changes.
- Other workers may work on the same project at the same time, each on its own branch (the extra ones in
  their own worktree). Never touch another ticket's branch or worktree. If `git checkout dev` says dev is
  already checked out somewhere else, another worker is merging right now: wait a minute and try again."""
TEST_ISOLATION_DOC = HERE / "docs" / "WORKER_TEST_ISOLATION.md"
TEST_ISOLATION_RULE = (
    "- Isolated test folder and DB (every project): NEVER run tests, migrations, seeds, resets, or\n"
    "  `docker compose` commands against a live/production DB or directly inside a live `docker compose`\n"
    "  directory. Always use a separate isolated test folder/worktree and an isolated test DB (separate\n"
    "  Compose project name, containers, volumes, ports, and test config; never the live DB or data\n"
    f"  directory), and clean up only your own test stack/folder afterwards (see `{TEST_ISOLATION_DOC}`)."
)
# the Mac worker (core/mac.py) may do anything on the Mac except these
MAC_NEVER_DO = """Never, even if asked in this task: erase or format disks, turn off SIP / FileVault /
the firewall, delete user folders or large sets of files (move to the Trash instead, never `rm -rf`
outside temp folders), send passwords, keys, tokens, .env files or Keychain contents anywhere,
change the login password or Apple ID, or touch anything involving money or payments.
Ask him first (NEEDS ME) before anything that can't be undone: deleting files for good, quitting
apps that may have unsaved work, sending messages or emails as him, uninstalling apps, shutting
down or restarting the Mac (that also stops Jarvis until he's back)."""


DEFAULT_HOST = "namangan"
DEFAULT_REMOTE_HOSTS = ("andijon", "namangan")
NODES_FILE = HERE / "config" / "nodes.json"
NODES: dict[str, dict] = {}
_nodes = {"mtime": 0.0}


def reload_nodes() -> bool:
    """Re-read config/nodes.json when modified on disk; returns True if the node map changed."""
    if not NODES_FILE.exists():
        if not NODES:
            return False
        NODES.clear()
        _nodes["mtime"] = 0.0
        return True
    try:
        mtime = NODES_FILE.stat().st_mtime
        if mtime == _nodes["mtime"]:
            return False
        raw = json.loads(NODES_FILE.read_text())
    except (OSError, json.JSONDecodeError) as e:
        logging.getLogger("jarvis.config").warning("can't read %s: %r", NODES_FILE.name, e)
        return False
    if not isinstance(raw, dict):
        return False
    data = {str(k).strip().lower(): v for k, v in raw.items() if str(k).strip() and isinstance(v, dict)}
    _nodes["mtime"] = mtime
    if data == NODES:
        return False
    NODES.clear()
    NODES.update(data)
    return True


if not under_tests():
    reload_nodes()


def remote_hosts() -> tuple[str, ...]:
    """Ordered tuple of configured remote Jarvis server names (falls back to andijon, namangan)."""
    reload_nodes()
    enabled = tuple(k for k, v in NODES.items() if v.get("enabled", True))
    return enabled or DEFAULT_REMOTE_HOSTS


REMOTE_HOSTS = remote_hosts()


def default_host() -> str:
    """Default execution host for server projects when no host is set on the project/ticket."""
    hosts = remote_hosts()
    env_def = os.environ.get("JARVIS_DEFAULT_HOST", "").strip().lower()
    if env_def in ("mac", *hosts):
        return env_def
    primary = os.environ.get("JARVIS_PRIMARY", "").strip().lower()
    if primary in hosts:
        return primary
    return DEFAULT_HOST if DEFAULT_HOST in hosts else hosts[0]


def node_info(host: str) -> dict:
    """Return node metadata dict from config/nodes.json (or empty dict)."""
    reload_nodes()
    return dict(NODES.get((host or "").strip().lower(), {}))


def node_user(host: str) -> str:
    h = (host or "").strip().lower()
    return str(node_info(h).get("user") or h)


def node_home(host: str) -> str:
    h = (host or "").strip().lower()
    info = node_info(h)
    if info.get("home"):
        return str(info["home"]).rstrip("/")
    return f"/home/{node_user(h)}"


def node_ssh_host(host: str) -> str:
    h = (host or "").strip().lower()
    return str(node_info(h).get("ssh_host") or h)


def node_ram_gb(host: str) -> int:
    try:
        return int(node_info(host).get("ram_gb") or 31)
    except (TypeError, ValueError):
        return 31


def project_host(project: str) -> str:
    """Execution host for a project's builds/workers: a configured server or 'mac'."""
    reload_projects()
    hosts = remote_hosts()
    host = str(PROJECTS.get(project, {}).get("host") or "").strip().lower()
    return host if host in ("mac", *hosts) else default_host()


def project_dirs(project: str, folder: str = "") -> list[Path]:
    """Folders a task for this project works in. `folder` (inside ~/dev) overrides the default."""
    if folder:
        path = (DEV / folder).resolve()
        if path.is_dir() and DEV in [path, *path.parents]:
            return [path]
    reload_projects()
    dirs = [DEV / f for f in PROJECTS.get(project, {}).get("folders", [])]
    return [d for d in dirs if d.is_dir()] or [DEV]


# real people depend on these: Sanjar is asked before every deploy, even if a node's projects.json lacks the flag
REAL_USER_PROJECTS = frozenset({"Theater", "School", "Obod Mahalla"})
REAL_USER_NAMES = ", ".join(sorted(REAL_USER_PROJECTS))   # for prompts and tool descriptions


def project_has_real_users(project: str) -> bool:
    reload_projects()
    return project in REAL_USER_PROJECTS or bool(PROJECTS.get(project, {}).get("real_users"))


def project_deploy_allowed(project: str) -> bool:
    """Going-live rule (Sanjar, 2026-12-31): projects still in development may deploy once tested, the lead decides;
    a project in REAL_USER_PROJECTS (or marked "real_users": true in projects.json) never does without his yes
    for the ticket. An explicit "deploy_allowed" overrides either way. Unknown projects: no."""
    reload_projects()
    cfg = PROJECTS.get(project)
    if cfg is None:
        return False
    if "deploy_allowed" in cfg:
        return bool(cfg["deploy_allowed"])
    return not project_has_real_users(project)


def project_stopped(project: str) -> str:
    """Why this project is stopped ("" = it's active). projects.json "stopped": true or "<date: reason>"
    (ticket 01bca363): Jarvis starts nothing for it and closes its open tickets, so its questions and
    failures don't sit on the board for days."""
    reload_projects()
    v = PROJECTS.get(project, {}).get("stopped")
    return (v.strip() or "stopped") if isinstance(v, str) else ("stopped" if v else "")


def set_project_stopped(project: str, reason: str | None) -> None:
    """Mark a project stopped (reason) or active again (None) in projects.json; it's reloaded at once."""
    reload_projects()
    data = json.loads(PROJECTS_FILE.read_text())
    if project not in data:
        raise KeyError(project)
    if reason is None:
        data[project].pop("stopped", None)
    else:
        data[project]["stopped"] = reason or "stopped"
    tmp = PROJECTS_FILE.with_name(f".{PROJECTS_FILE.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(PROJECTS_FILE)
    reload_projects()


def projects_text(max_about: int = 160) -> str:
    reload_projects()
    lines = []
    for name, p in PROJECTS.items():
        board = "" if p.get("board") else ", no board"
        host = project_host(name)
        # after the folders, not inside the [host] bracket: that bracket is parsed/tested as "[host]" (08da2487 broke it)
        deploy = ", deploy allowed" if project_deploy_allowed(name) else (", real users: deploy needs Sanjar" if project_has_real_users(name) else "")
        stopped_reason = project_stopped(name) if p.get("stopped") else ""
        stopped = f" [STOPPED: {stopped_reason[:60]}]" if p.get("stopped") else ""
        about = " ".join(str(p.get("about") or "").split())
        if stopped:
            about = ""
        elif len(about) > max_about:
            about = about[:max_about - 1].rstrip() + "…"
        folders = ", ".join(p.get("folders") or []) or "unknown"
        desc = f"{about} " if about else ""
        lines.append(f"- {name} [{host}]{stopped}: {desc}(folders: {folders}{board}{deploy})")
    return "\n".join(lines)
