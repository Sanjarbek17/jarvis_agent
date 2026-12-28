"""A project's AGENTS.md and its own skills, to read in the app and website chats (ticket 203660ef).

Viewing only. AGENTS.md lives in the project's main (first) folder; skills are the project's own:
<folder>/.claude/skills/<name>/SKILL.md, <folder>/.agents/skills/<name>/SKILL.md or <folder>/skills/<name>/SKILL.md,
never Sanjar's global ones. Everything shown goes through memory.scrub, so a secret value that ended up in a file is hidden.
"""
import re
from pathlib import Path

from .config import DEV, PROJECTS, reload_projects
from .memory import scrub

SKILL_DIRS = (".claude/skills", ".agents/skills", "skills")
MAX_CHARS = 200_000


def _folders(project: str) -> list[Path]:
    reload_projects()
    return [DEV / f for f in PROJECTS.get(project, {}).get("folders", [])]


def _read(path: Path) -> str:
    return scrub(path.read_text(errors="replace")[:MAX_CHARS])


def _describe(text: str) -> str:
    """The skill's one-line description: `description:` in its front matter, else its first text line."""
    m = re.match(r"---\s*\n(.*?)\n---", text, re.S)
    if m:
        d = re.search(r"^description:\s*(.+?)(?=\n\S|\Z)", m.group(1), re.S | re.M)
        if d:
            return " ".join(d.group(1).strip().strip("'\">|-").split())[:240]
        text = text[m.end():]
    for line in text.splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line[:240]
    return ""


def _skill_files(folders: list[Path]) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for folder in folders:
        for sub in SKILL_DIRS:
            for f in sorted((folder / sub).glob("*/SKILL.md")):
                found.setdefault(f.parent.name, f)
    return found


def guide(project: str) -> dict:
    """{agents: {path, text} | None, skills: [{name, description}], note}: `note` says why something is missing."""
    folders = _folders(project)
    there = [f for f in folders if f.is_dir()]
    if not folders:
        return {"agents": None, "skills": [], "note": "This project has no folder on the list."}
    if not there:
        return {"agents": None, "skills": [],
                "note": "This project's folder is not on the server that answers the app (it lives on another computer)."}
    agents = None
    for f in there:
        p = f / "AGENTS.md"
        if p.is_file():
            agents = {"path": str(p.relative_to(DEV)), "text": _read(p)}
            break
    skills = [{"name": n, "description": scrub(_describe(f.read_text(errors="replace")[:4000]))}
              for n, f in _skill_files(there).items()]
    note = "" if agents else "This project has no AGENTS.md yet."
    return {"agents": agents, "skills": skills, "note": note}


def skill_text(project: str, name: str) -> str | None:
    f = _skill_files([d for d in _folders(project) if d.is_dir()]).get(name)
    return _read(f) if f else None
