"""A project's AGENTS.md and its own skills, to read in the app and website chats (ticket 203660ef).

Viewing only. AGENTS.md lives in the project's main (first) folder; skills are the project's own:
<folder>/.claude/skills/<name>/SKILL.md, <folder>/.agents/skills/<name>/SKILL.md or <folder>/skills/<name>/SKILL.md,
never Sanjar's global ones. Everything shown goes through memory.scrub, so a secret value that ended up in a file is hidden.
"""
import re
import logging
from pathlib import Path

from .config import DEV, NODE_NAME, PROJECTS, reload_projects, remote_hosts
from .memory import scrub

SKILL_DIRS = (".claude/skills", ".agents/skills", "skills")
MAX_CHARS = 200_000
log = logging.getLogger("jarvis.projectguide")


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


def guide_local(project: str) -> dict:
    """What this node has of the project: {found, agents: {path, text} | None, skills: [{name, description}], note}.
    found is False when none of the project's folders is on this node (another node holds it)."""
    folders = _folders(project)
    there = [f for f in folders if f.is_dir()]
    if not folders:
        return {"found": True, "agents": None, "skills": [], "note": "This project has no folder on the list."}
    if not there:
        return {"found": False, "agents": None, "skills": [], "note": ""}
    agents = None
    for f in there:
        p = f / "AGENTS.md"
        if p.is_file():
            agents = {"path": str(p.relative_to(DEV)), "text": _read(p)}
            break
    skills = [{"name": n, "description": scrub(_describe(f.read_text(errors="replace")[:4000]))}
              for n, f in _skill_files(there).items()]
    return {"found": True, "agents": agents, "skills": skills,
            "note": "" if agents else "This project has no AGENTS.md yet."}


def skill_local(project: str, name: str) -> str | None:
    f = _skill_files([d for d in _folders(project) if d.is_dir()]).get(name)
    return _read(f) if f else None


def _other_nodes(project: str) -> list[str]:
    """The project's own node first, then the rest; never this node."""
    from .config import project_host
    hosts = [project_host(project), *remote_hosts(), "mac"]
    return [h for h in dict.fromkeys(hosts) if h != NODE_NAME]


async def _ask_nodes(project: str, path: str, payload: dict, good) -> dict | None:
    from . import remote
    for host in _other_nodes(project):
        try:
            res = await remote.call_node(host, "POST", path, payload, timeout=15.0)
        except Exception as e:
            log.warning("guide of %s from %s failed: %s", project, host, type(e).__name__)
            continue
        if isinstance(res, dict) and res.get("ok") and good(res):
            return res
    return None


def _clean(d: dict) -> dict:
    """Whatever came from another node is scrubbed again here."""
    out = {"agents": None, "skills": [], "note": scrub(str(d.get("note") or ""))}
    if d.get("agents"):
        out["agents"] = {"path": scrub(str(d["agents"].get("path") or "")), "text": scrub(str(d["agents"].get("text") or ""))}
    out["skills"] = [{"name": str(k.get("name") or ""), "description": scrub(str(k.get("description") or ""))}
                     for k in d.get("skills") or []]
    return out


async def guide(project: str) -> dict:
    """{agents, skills, note} from this node, or from the node that has the project's folder (node agent link)."""
    local = guide_local(project)
    if local.pop("found"):
        return local
    res = await _ask_nodes(project, "/projects/guide", {"project": project}, lambda r: r.get("found"))
    if res:
        return _clean(res)
    return {"agents": None, "skills": [],
            "note": "This project's folder is on another computer and it didn't answer. Try again in a minute."}


async def skill_text(project: str, name: str) -> str | None:
    if guide_local(project)["found"]:
        return skill_local(project, name)
    res = await _ask_nodes(project, "/projects/guide/skill", {"project": project, "skill": name},
                           lambda r: r.get("text") is not None)
    return scrub(res["text"]) if res else None
