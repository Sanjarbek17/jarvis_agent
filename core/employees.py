"""Employees instead of anonymous workers (ticket 76a71d75).

An employee has a fixed job, its own working rules and a lasting memory. Jarvis (the lead) assigns a ticket to one
(`employee` on the ticket); the runner then starts the run as that employee: the worker prompt gets the job, the
rules and the memory. Employees work across ALL projects, so the memory is split in two on purpose:

    <var>/employees/<id>/general.md            lessons that hold everywhere (Sanjar's taste, how he likes things)
    <var>/employees/<id>/projects/<project>.md that project's details; only loaded for a run on that project

The staff list is config/employees.json (easy to edit; add an entry to hire someone). A ticket filed with no employee gets one
from `pick()` (localboard.add_ticket). Several employees on one piece of work: core/teamwork.py. Live status: `status()`.
"""
import json
import re
import time
from pathlib import Path

from .config import HERE, REAL_USER_NAMES
from .paths import VAR

STAFF_FILE = HERE / "config" / "employees.json"
ROOT = VAR / "employees"
MAX_MEMORY_CHARS = 6000          # a memory file loaded into a prompt is cut to its newest part
_ID = re.compile(r"[^a-z0-9-]+")


# Sanjar renamed Builder to Programmer (ticket 8e88e448). The ids stay (old tickets, memory files and worker records
# use them); the shown names changed, and the new names resolve to the same ids.
ALIASES = {"programmer": "builder", "programmer-2": "builder-2"}


def norm(name: str) -> str:
    n = _ID.sub("-", (name or "").strip().lower()).strip("-")
    return ALIASES.get(n, n)


def staff() -> dict[str, dict]:
    """{id: {name, job, rules}} from config/employees.json; {} if the file is missing or broken."""
    try:
        data = json.loads(STAFF_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return {norm(k): {"name": v.get("name") or k, "job": v.get("job", ""), "rules": list(v.get("rules") or [])}
            for k, v in data.items() if isinstance(v, dict) and norm(k)}


def get(name: str) -> dict | None:
    e = staff().get(norm(name))
    return {"id": norm(name), **e} if e else None


def resolve(name: str) -> str:
    """The employee id for a name or id, "" for none; ValueError if it names nobody on the staff."""
    n = norm(name)
    if not n or n in ("none", "-"):
        return ""
    if n not in staff():
        raise ValueError(f"no employee {name!r}. Staff: {', '.join(staff()) or 'none'}")
    return n


KEYWORDS = {                      # job -> words in a ticket that point to it (checked after "led by <employee>")
    "tester": ("test the", "verify", "qa ", "reproduce", "check that it works", "try it like"),
    "researcher": ("research", "find out", "compare", "investigate", "options for", "which library"),
    "designer": ("mockup", "redesign", "ui design", "layout", "look of", "screen design"),
    "game-designer": ("game design", "puzzle", "pacing", "kanji order", "gameplay"),
    "code-reviewer": ("code review", "review the code", "folder structure", "file structure", "flat folder"),
    "artist-3d": ("3d ", "animation", "lighting", "render", "3d scene", "crash scene"),
    "investigator": ("crash video", "dashcam footage", "crash footage", "analyse the footage", "analyze the footage",
                     "frame by frame", "analyse the video", "analyze the video",
                     "analyse the crash", "analyze the crash", "video analysis"),
}
DEFAULT = "builder"


_PREAMBLE = re.compile(r"\A\s*Needed by ticket .*?so the lead files it here\.\s*", re.S)
# A doer counts only when it opens the title or the request (ticket 9d917465): "Have a tester ...", "A Tester should ...",
# or a title that starts with the name ("Tester: ...", "Tester retest of ..."), never a mention in mid-sentence.
_DOER = (r"\A\W*(?:please )?(?:(?:have|let|ask|get|tell) (?:a|an|the|our) {n}\b"
         r"|(?:a|an|the) {n} (?:should|must|needs? to|has to)\b)")
_DOER_TITLE = r"\A\W*(?:the )?{n}\b(?![ -]\d)"   # not "Programmer 2" for the plain Programmer
_PRODUCING = re.compile(r"\A\W*(?:please )?(?:make|create|write|build|add)\b\W*")
_MAKER_JOBS = ("designer", "artist-3d", "game-designer")


def _kw(k: str, start: bool = False) -> str:
    """A keyword as a pattern: whole word. A single word may take s/es/ing ("mockups", "rendering"); a phrase and a
    word ending in a space or digit match exactly ("crash video" is not "crash videos", a file chore; "redesigned" is
    not "redesign": a code change that says so, ticket a16d3335)."""
    k = k.strip()
    ending = r"(?:s|es|ing)?" if k[-1:].isalpha() and " " not in k else ""
    return ("" if start else r"\b") + re.escape(k) + ending + r"\b"
_CHANGE_OPENING = re.compile(r"\A\W*(?:please )?(?:fix|make|add|move|change|rename|remove|replace|stop|let|show|use|build|implement|"
                             r"update|refactor|write|create|set|turn|wire|handle|keep|split|merge|drop)\b(?! sure\b)")


_ANALYSE_VIDEO = re.compile(r"\b(?:analy[sz]\w*|measur\w*|frame[- ]by[- ]frame|reconstruct\w*)\b.{0,60}\b(?:video|dashcam|footage|clip)\b"
                            r"|\b(?:video|dashcam|footage|clip)\b.{0,60}\b(?:analy[sz]\w*|measur\w*)\b"
                            r"|\b(?:crash video|dashcam|footage) analysis\b|\bvideo analysis\b", re.I | re.S)
_BUILD_SCENE = re.compile(r"\b(?:build\w*|model\w*|creat\w*|make|making|render\w*|construct\w*)\b.{0,60}\b(?:3d|scene)\b"
                          r"|\b3d (?:crash )?(?:scene|model|reconstruction)\b", re.I | re.S)


_EXISTING_ANALYSIS = re.compile(r"\b(?:from|using|based on|per|with|after)\s+(?:the\s+|its\s+|that\s+)?(?:[\w'-]+\s+){0,4}?"
                                r"(?:analysis|analyses|report)\b", re.I)


def mixes_video_and_scene(title: str, text: str = "", after: str = "") -> str:
    """A refusal when one ticket asks both to analyse a crash video and to build the 3D scene (ticket 7e4a12b1):
    the scene must not start from an unchecked analysis. Empty when fine. A ticket chained with `after` is the intended
    second ticket, and a mention of an existing analysis ("from the checked video analysis") is not a request for one
    (ticket 1a03c140)."""
    if (after or "").strip():
        return ""
    body = _EXISTING_ANALYSIS.sub(" ", _PREAMBLE.sub("", f"{title}\n{text}"))
    if _ANALYSE_VIDEO.search(body) and _BUILD_SCENE.search(body):
        return ("Not filed: this ticket mixes analysing a crash video with building the 3D scene. File the analysis first "
                "for the Investigator, check its report, then file the 3D Artist ticket for the scene chained with `after` "
                "on the analysis ticket.")
    return ""


_CRASH_VIDEO = re.compile(r"\b(?:crash(?:es|ed)?|collisions?|accidents?|dashcam)\b", re.I)


def is_crash_scene_ticket(title: str, text: str = "") -> bool:
    """True when a ticket asks to build/render the 3D scene of a crash or its video (ticket 46e15613)."""
    body = _PREAMBLE.sub("", f"{title}\n{text}")
    return bool(_BUILD_SCENE.search(body) and _CRASH_VIDEO.search(body))


def _resolve_or_empty(name: str) -> str:
    try:
        return resolve(name or "")
    except ValueError:
        return ""


def scene_needs_analysis(project: str, title: str, text: str, emp: str, after: str, tickets: list) -> str:
    """A refusal when a 3D Artist ticket about a crash video has no finished Investigator ticket behind it: none Done on
    the same project and none named in `after` (ticket 46e15613). Empty when fine. `tickets`: the project's tickets."""
    who = _resolve_or_empty
    if who(emp) != "artist-3d" or not is_crash_scene_ticket(title, text):
        return ""
    inv = [t for t in tickets if who(getattr(t, "employee", "")) == "investigator"]
    if any(t.jarvis == "Done" for t in inv):
        return ""
    refs = {r.strip() for r in (after or "").split(",") if r.strip()}
    if any(t.ref in refs for t in inv):
        return ""
    return ("Not queued: this 3D Artist ticket builds a crash scene from a video, but no Investigator ticket on "
            f"{project} is Done. File the video analysis for the Investigator first, check its report, then queue "
            "this one with `after` set to the analysis ticket's ref.")


def _names(emp: str, e: dict) -> set[str]:
    """Every way a ticket can name an employee: display name, id, and the old/new alias pairs."""
    return {e["name"].lower(), emp, *(a for a, i in ALIASES.items() if i == emp), *(i for a, i in ALIASES.items() if a == emp)}


def pick(title: str, text: str = "", exclude: str = "") -> str:
    """The employee a ticket with no explicit one goes to (the lead assigns by job). In order: the one it says leads it
    ("led by the Game Designer"), the one it names as the doer ("Have a builder ...", "A Tester should ..."), a request
    that opens with a change (fix, make, add, move, "In `file`, ...") goes to a Programmer, then trigger words as whole words
    in the title only (never the body), else the Programmer (never `exclude`). "" only if no one else is on the staff.
    exclude: an employee never chosen (the one who handed the work over)."""
    st = staff()
    if not st:
        return ""
    others = [e for e in st if e != exclude]
    builder = next((e for e in others if e == DEFAULT or e.startswith(DEFAULT)), others[0] if others else "")
    body = _PREAMBLE.sub("", text or "", count=1)
    low = f"{title}\n{body}".lower()
    for emp, e in st.items():
        if emp == exclude:
            continue
        for name in _names(emp, e):
            if re.search(r"\b(led|lead|owned|run) by (the )?" + re.escape(name) + r"\b", low):
                return emp
    t = " ".join((title or "").split()).lower()
    opening = " ".join(body.split()).lower()[:300]
    for emp in others:
        for name in _names(emp, st[emp]):
            n = re.escape(name)
            if (re.search(_DOER.format(n=n), t) or re.search(_DOER_TITLE.format(n=n), t)
                    or re.search(_DOER.format(n=n), opening)):
                return emp
    if builder and (_CHANGE_OPENING.match(t) or (t.startswith("in ") and "`" in t[:120])):
        m = _PRODUCING.match(t)
        if m:   # "Create a mockup of ...": a specialist wins when its keyword is the thing being made
            lead = t[m.end():]
            for emp in _MAKER_JOBS:
                if emp in st and emp != exclude and any(re.match(r"(?:\w+ ){0,3}?" + _kw(k, True), lead) for k in KEYWORDS[emp] if k != "layout"):
                    return emp
        return builder
    best = max(((sum(bool(re.search(_kw(k), t)) for k in kw), emp)
                for emp, kw in KEYWORDS.items() if emp in st and emp != exclude), default=(0, ""))
    if best[0]:
        return best[1]
    return builder


def describe_staff() -> str:
    """The current staff for a tool description: "id (Name: job)" per employee, from config/employees.json."""
    return "; ".join(f"{k} ({v['name']}: {v['job']})" for k, v in staff().items()) or "none"


# ---- memory -------------------------------------------------------------------------------------------------------

def general_file(emp: str) -> Path:
    return ROOT / norm(emp) / "general.md"


def project_file(emp: str, project: str) -> Path:
    slug = re.sub(r"[^a-z0-9]+", "-", project.lower()).strip("-") or "project"
    return ROOT / norm(emp) / "projects" / f"{slug}.md"


def _read(path: Path) -> str:
    try:
        text = path.read_text().strip()
    except OSError:
        return ""
    return text if len(text) <= MAX_MEMORY_CHARS else "…" + text[-MAX_MEMORY_CHARS:]


def remember(emp: str, text: str, project: str = "") -> Path:
    """Add one lesson to the employee's lasting memory: general when project is empty, else only that project's."""
    emp = resolve(emp)
    if not emp:
        raise ValueError("no employee given")
    text = " ".join((text or "").split())
    if not text:
        raise ValueError("nothing to remember")
    path = project_file(emp, project) if project else general_file(emp)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(f"- ({time.strftime('%Y-%m-%d')}) {text}\n")
    return path


def memory(emp: str, project: str) -> dict:
    """What a run of this employee on this project loads: its general memory and ONLY that project's notes."""
    return {"general": _read(general_file(emp)), "project": _read(project_file(emp, project)) if project else ""}


def detail(emp: str) -> dict | None:
    """Read-only profile for the app (ticket 28a33d62): job, full rules, skills and the lasting memory, from the real
    files. Employees have no skills of their own: a run's prompt (prompt_block) carries only job, rules and memory,
    and the worker starts in the project's folder, so it uses that project's skills (GET /api/projects/<p>/guide).
    Memory text is scrubbed of secrets; `projects` are the ones the employee has notes for."""
    from .memory import scrub
    e = get(emp)
    if not e:
        return None
    pdir = ROOT / e["id"] / "projects"
    notes = [{"project": f.stem, "text": scrub(_read(f))} for f in sorted(pdir.glob("*.md"))] if pdir.is_dir() else []
    notes = [n for n in notes if n["text"]]
    return {**e, "skills": {"own": [], "note": f"{e['name']} has no skills of their own. On a ticket they use the skills of the project they work on (see that project's guide)."},
            "memory": {"general": scrub(_read(general_file(e["id"]))), "projects": notes}}


# ---- chain of command (ticket 5e6b4fcc) ---------------------------------------------------------------------------

CHAIN_OF_COMMAND = f"""
CHAIN OF COMMAND (Sanjar's rule): you report ONLY to Jarvis, the lead. Only the lead talks to Sanjar.
- Never message, call or question Sanjar yourself (no send_file.py, no Telegram, no asking him in a note). Your final
  `NEEDS ME:` line goes to the lead, not to him: the lead answers from what Sanjar already said, and only asks him,
  in its own words, when it truly needs him. So write that line as a complete question with its context: you do not
  remember his chats with the lead, the lead does.
- "The owner" in your rules means the EMPLOYEE who owns a file in a team plan (message them through the team inbox),
  never Sanjar.
- Work the ticket needs that lies outside your part (another employee's files, another project, a missing tool, a
  follow-up) is never dropped silently and never bounced to Sanjar. Put one line per item anywhere in your final
  message: `HANDOFF: <what is needed and why>`. The lead files it as a ticket and assigns it.
  Every HANDOFF line becomes a real ticket, so use it ONLY for concrete work someone must do (a bug to fix, a file to
  change). Never for a "if X fails, ..." note, a status remark, a reminder that the lead re-queues or checks
  something, or work an existing ticket already covers: say those in your summary as plain text.
- Permissions stay Sanjar's own: push to main, deploys of projects with real users ({REAL_USER_NAMES}),
  payments, passwords, deleting real data, anything that can't be undone. Deploying a tested project still in
  development is the lead's call, not his: ask the lead, never Sanjar.
  Ask with `NEEDS ME:`; the lead always passes those to him and never answers them for him.
"""
HANDOFF = "HANDOFF:"


def split_handoffs(result: str) -> tuple[str, list[str]]:
    """(result without its `HANDOFF:` lines, the handoff requests): work an employee found outside its part."""
    keep, items = [], []
    for line in (result or "").splitlines():
        t = line.strip().lstrip("-*• ").strip()
        if t.upper().startswith(HANDOFF):
            if item := t[len(HANDOFF):].strip():
                items.append(item)
        else:
            keep.append(line)
    return "\n".join(keep).strip(), items


_TICKET_STATE = r"(\b[0-9a-f]{8}\b|\b(fails?|failed|stopped|re-?queue\w*|re-?run\w*|re-?running)\b)"
_NOISE = (
    # a conditional note about a ticket's state (a ticket ref or fail/stopped/re-queue/re-run in the same line), not work;
    # "If the DB is down, /health returns 500: fix it" has none of these and is real work
    re.compile(rf"^(?=(if|when|in case|should|once|unless)\b)(?=.*{_TICKET_STATE})", re.I),
    re.compile(r"^(none|nothing|n/?a|no (handoff|follow-?up)s?\b)", re.I),
    re.compile(r"\b(the )?lead (should|needs? to|must|has to|will|can)\b.*\b(re-?queue|re-?run|restart|check|watch|"
               r"look|confirm|verify|update|set|mark|stop|start)", re.I),                 # a board action only the lead has
    re.compile(r"\b(re-?queue|re-?run)\b.*\b(if|when)\b|\b(if|when)\b.*\b(fails?|failed|stopped|crash\w*|ends?)\b"
               r".*\b(re-?queue|re-?run|re-?start)", re.I),
)
_WORD = re.compile(r"[a-z0-9]{3,}")
_FILLER = {"the", "and", "for", "that", "this", "with", "then", "after", "before", "can", "start", "ticket", "needs", "need"}


def is_noise_handoff(item: str) -> bool:
    """A HANDOFF line that is a conditional note, a status remark or a board action for the lead: not work to file
    (ticket 8e5f6bde). Real work ("Fix the crash in X") passes."""
    t = (item or "").strip().strip("`*_ ")
    return not t or any(r.search(t) for r in _NOISE)


_COMPOUND = re.compile(r"\b[a-z0-9]{3,}(?:[-_][a-z0-9]{3,})+\b")


def _compounds(text: str) -> set[str]:
    return set(_COMPOUND.findall((text or "").lower()))


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower()) if w not in _FILLER}


def repeats(item: str, titles: list[str], floor: float = 0.6) -> str:
    """The existing title that already says (nearly) what the item says: 3+ shared words and at least `floor` of the
    item's own words ("" when none)."""
    a = _words(item)
    ca = _compounds(item)
    for t in titles:
        if not a or len(a & (b := _words(t))) < 3:
            continue
        # the same hyphenated name ("lane-dash") plus 2 more shared words is the same subject worded differently
        if len(a & b) / len(a) >= floor or ca & _compounds(t):
            return t
    return ""


_REF = re.compile(r"\b[0-9a-f]{8}\b")


def follow_ups_of(text: str, tickets) -> list:
    """Tickets that were filed automatically from a ticket the text names (a report's handoffs). Their titles
    are worded by the worker, so a title comparison misses them: the lead filed a fix for a report that already had
    follow-ups for the same fixes (ticket 4c274c9e)."""
    refs = set(_REF.findall((text or "").lower()))
    return [t for t in tickets if (getattr(t, "prev", "") or "") in refs and (t.prev or "")]


def unfiled_reason(item: str, titles: list[str]) -> str:
    """Why a handoff must not become a ticket ("" = file it): a note that is not work, or one an open ticket already
    says. `titles` are the open tickets and the current card's title. The one place that decides what a handoff is."""
    if is_noise_handoff(item):
        return "a note, not work"
    if t := repeats(item, titles):
        return f"repeats the ticket \"{t[:80]}\""
    return ""


# ---- the prompt ---------------------------------------------------------------------------------------------------

def _decisions(text: str) -> str:
    text = (text or "").strip()
    return ("\nWHAT SANJAR AND THE LEAD ALREADY AGREED (from their chats; the lead passes it on because you were not "
            f"there; treat it as settled):\n{text}\n") if text else ""


def prompt_block(emp: str, project: str, cli: str = "", decisions: str = "") -> str:
    """The text added to a worker's prompt when its ticket is assigned to an employee ("" for none/unknown)."""
    e = get(emp)
    if not e:
        return ""
    mem = memory(e["id"], project)
    rules = "\n".join(f"- {r}" for r in e["rules"]) or "- (none beyond the standing rules)"
    cli = cli or f"{HERE / '.venv/bin/python'} {HERE / 'scripts/employee.py'}"
    return f"""
YOU ARE AN EMPLOYEE: {e['name']} (id `{e['id']}`), working for Jarvis the lead.
Your job: {e['job']}
Your working rules:
{rules}

Your lasting memory (it stays between runs; you work on all of Sanjar's projects):
General lessons (hold everywhere):
{mem['general'] or '(nothing yet)'}
Notes about this project, {project} (only this project's; never mix in details of others):
{mem['project'] or '(nothing yet)'}

Before you finish, save what a later run should know (one short line each; no secrets):
  `{cli} remember {e['id']} --general "<a lesson that holds on every project>"`
  `{cli} remember {e['id']} --project "{project}" "<a detail only about this project>"`
If your ticket says you work with other employees on one piece of work, follow its team plan (see the team notes in the ticket).
{CHAIN_OF_COMMAND}{_decisions(decisions)}"""


# ---- who works on what --------------------------------------------------------------------------------------------

def status(workers: list[dict]) -> list[dict]:
    """One row per employee on the staff: busy with the running worker's ticket, or idle.
    workers: runner.snapshot()["workers"]. An employee on two tickets at once shows the one started first and
    `also` lists the rest."""
    mine: dict[str, list[dict]] = {}
    for w in workers:
        if w.get("employee"):
            mine.setdefault(w["employee"], []).append(w)
    out = []
    for emp, e in staff().items():
        runs = sorted(mine.get(emp, []), key=lambda w: w.get("started", 0))
        row = {"id": emp, "name": e["name"], "job": e["job"], "state": "busy" if runs else "idle",
               "project": "", "ticket": "", "title": "", "step": "", "plain_step": "", "started": 0.0, "host": ""}
        if runs:
            w = runs[0]
            row.update(project=w.get("project", ""), ticket=w.get("ref", ""), title=w.get("plain_title") or w.get("title", ""),
                       step=w.get("step", ""), plain_step=w.get("plain_step", ""), started=w.get("started", 0.0),
                       host=w.get("host", ""))
            row["also"] = [x.get("ref", "") for x in runs[1:]]
        out.append(row)
    return out
