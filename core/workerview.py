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
        cmd = s[8:].strip()
        return f"Running {cmd}" if cmd else "Running a command"
    if low == "searching the code":
        return "Looking through the code"
    if low == "planning the steps":
        return "Planning the steps"
    if low.startswith("writing:"):
        return "Writing: " + s[8:].strip()
    if low.startswith("calling "):
        return "Using the tool " + s[8:]
    return s[:1].upper() + s[1:]
