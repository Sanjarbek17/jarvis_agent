"""Plain wording for the website's Workers page (ticket c70a5f70): a short readable title, the loop stage
("Round 3 of 5", "Building") and the worker's current step as a sentence, all derived from what the runner
already knows (ticket title and the worker's latest tool step)."""
import re

_LOOP = re.compile(r"^\s*\[(?:BC|Story|Scenario \d+)\s*Loop\s+(?P<slug>[^\]\s]*?)\s*(?:R(?P<r>\d+)\s*/\s*(?P<n>\d+))?\s*\]\s*", re.I)
_ROLE = re.compile(r"^(?P<role>Builder|Critic|Reviewer|Judge)\s*:\s*", re.I)
_PHASE = {"builder": "Building", "critic": "Reviewing", "reviewer": "Reviewing", "judge": "Judging"}
_SHOUT = re.compile(r"\b[A-Z]{3,}(?:\s+[A-Z]{3,})+\b")
MAX_TITLE = 90


def loop_stage(title: str) -> dict:
    """{round, rounds, phase} for a loop ticket, {} for any other."""
    m = _LOOP.match(title or "")
    if not m:
        return {}
    rest = _ROLE.match(title[m.end():])
    out = {"phase": _PHASE.get(rest.group("role").lower(), "") if rest else ""}
    if m.group("r"):
        out.update(round=int(m.group("r")), rounds=int(m.group("n")))
    return out


def plain_title(title: str, project: str = "") -> str:
    """The ticket title without the loop tag, the role prefix and a repeated project name, cut at a word."""
    t = (title or "").strip()
    m = _LOOP.match(t)
    if m:
        t = t[m.end():]
        t = _ROLE.sub("", t, count=1)
    if project and t.lower().startswith(project.lower() + ":"):
        t = t[len(project) + 1:]
    t = " ".join(t.split()).strip(" -:,")
    t = _SHOUT.sub(lambda m: m.group(0).lower(), t)     # "DESIGN IMAGES ONLY" is shouting, not an acronym
    t = t[:1].upper() + t[1:]
    if len(t) > MAX_TITLE:
        cut = t[:MAX_TITLE].rsplit(" ", 1)[0].rstrip(" ,;:.-")
        t = (cut or t[:MAX_TITLE]) + "…"
    return t or (title or "").strip()


# What a shell command is for, by the program it uses. Checked in order, first hit wins.
_KINDS = [
    (r"\b(pytest|unittest|jest|vitest|npm (run )?test|cargo test|go test)\b|gradlew?\b.*\b(test|check)", "Running the tests"),
    (r"\b(gradlew?|xcodebuild|flutter build|cargo build|npm run build|make|docker build|tsc)\b", "Building the project"),
    (r"\bgit\s+(commit|merge|push|pull|checkout|switch|rebase|stash|branch|worktree|add|status|diff|log|fetch|clone)\b", "Working with git"),
    (r"\b(ssh|scp|rsync|sftp)\b", "Working on another computer"),
    (r"\b(curl|wget|http)\b", "Contacting a web service"),
    (r"\b(playwright|chromium|chrome|firefox|selenium|screenshot)\b", "Checking the page in a browser"),
    (r"\b(ffmpeg|ffprobe|manim|sox|convert|magick)\b", "Processing video or images"),
    (r"\b(docker|docker-compose|systemctl|journalctl|nginx|service)\b", "Managing a service"),
    (r"\b(pip|uv|npm|yarn|pnpm|apt|apt-get|brew)\s+(install|add|update|sync)\b", "Installing packages"),
    (r"\b(grep|rg|find|ls|cat|head|tail|sed|awk|wc|tree|stat|diff)\b", "Looking through files"),
    (r"\b(python3?|node|bash|sh|ruby|perl)\b", "Running a script"),
    (r"\b(mkdir|cp|mv|rm|touch|chmod|ln)\b", "Managing files"),
]
_CMDISH = re.compile(r"[;&|$`<>(){}\\=]|(^|\s)(~|\.{0,2}/)|\s-{1,2}[A-Za-z]|\b[\w.-]+/[\w.-]+")
_BIN = re.compile(r"^(cd|sudo|export|echo|source|git|npm|pip|uv|python3?|node|ls|cat|make|docker|ssh|curl|gradlew?|\./\S+)\b", re.I)


def describe_command(text: str) -> str:
    """A plain sentence for the 'running: ...' part of a step. Claude's own one-line description of a command
    is kept; a raw shell command (chains, pipes, variables, paths) is never shown, as it can hold secrets and
    paths. It becomes what the command is for ('Building the project')."""
    t = " ".join((text or "").split())
    if not t:
        return "Running a command"
    if len(t.split()) >= 2 and not _CMDISH.search(t) and not _BIN.match(t):
        return t[:1].upper() + t[1:]
    for pat, label in _KINDS:
        if re.search(pat, t, re.I):
            return label
    return "Running a command"


def plain_step(step: str) -> str:
    """One plain sentence for the runner's terse step ('editing Api.kt', 'running: pytest')."""
    s = " ".join((step or "").split())
    low = s.lower()
    if not s or low in ("starting", "unknown step"):
        return "Getting started"
    if low == "finishing up":
        return "Wrapping up and saving the result"
    if low.startswith("editing "):
        what = s[8:]
        return "Changing the code" if what == "files" else f"Editing {what}"
    if low.startswith("reading "):
        what = s[8:]
        return "Reading the project" if what == "files" else f"Reading {what}"
    if low.startswith("running:"):
        return describe_command(s[8:].strip())
    if low == "searching the code":
        return "Looking through the code"
    if low == "planning the steps":
        return "Planning the steps"
    if low.startswith("writing:"):
        return "Writing: " + s[8:].strip()
    if low.startswith("calling "):
        return "Using the tool " + s[8:]
    return s[:1].upper() + s[1:]


SAID = "said: "      # board log line "• said: <the worker's own sentence>" (ticket 309586a5)


def say_text(text: str, limit: int = 1500) -> str:
    """The worker's own sentence for the log: whitespace folded, secrets scrubbed, kept in full up to `limit`."""
    from .memory import scrub
    t = scrub(" ".join((text or "").split()))
    return t if len(t) <= limit else t[:limit].rsplit(" ", 1)[0] + "…"


def log_line(line: str) -> str:
    """A board log line made readable: '• running: <raw command>' becomes what the command is for.
    Everything else (the worker's sentences, results) is unchanged."""
    if line.startswith("• ") and not line.startswith("• " + SAID):
        return "• " + plain_step(line[2:])
    return line


def note_text(step: str) -> str:
    """The ticket note / 'Working' text for a step: a plain sentence, the worker's own words when it spoke."""
    if step.startswith(SAID):
        return step[len(SAID):][:300]
    return plain_step(step)
