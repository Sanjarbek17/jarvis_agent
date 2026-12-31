"""The Code Reviewer works on its own in the background (ticket c015af84).

When another employee's ticket finishes Done AND changed code, a review ticket for the Code Reviewer is queued on
the same project's board. The first review a project ever gets also covers its whole folder structure.

Chain, with a fixed end so reviewer and builder can never loop (kinds are kept in STATE/autoreview.json, not in
anything a worker can edit):

    normal ticket --Done+code--> review --PROBLEMS--> fix (Programmer) --Done+code--> check --> end
                                        --CLEAN-----> end, Sanjar gets nothing

Only a "normal" ticket starts a chain. Reviewer tickets filed by hand, reviews, fixes' checks and stopped projects
start nothing. The code files the fix ticket from the review's result (a `VERDICT:` line and a bullet list), so a
prompt that goes wrong cannot add a second round.
"""
import json
import logging
import re
import subprocess
from pathlib import Path

from . import board, employees
from .config import STATE, project_dirs, project_stopped

log = logging.getLogger("jarvis.autoreview")
FILE = STATE / "autoreview.json"
REVIEWER = "code-reviewer"
BUILDER = "builder"
CODE_EXT = {".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte", ".dart", ".kt", ".java", ".swift", ".go",
            ".rs", ".c", ".cc", ".cpp", ".h", ".hpp", ".cs", ".rb", ".php", ".sh", ".html", ".css", ".scss", ".sql",
            ".gradle", ".lua"}
MAX_LISTED = 40
_VERDICT = re.compile(r"^\W*VERDICT:\s*(CLEAN|PROBLEMS)\b", re.I | re.M)


def _load() -> dict:
    try:
        data = json.loads(FILE.read_text())
    except (OSError, ValueError):
        data = {}
    data.setdefault("structure_done", [])    # projects whose whole structure was already queued for review
    data.setdefault("reviewed", {})          # original ref -> its review ref (one review per ticket)
    data.setdefault("tickets", {})           # reviewer-chain ticket ref -> {"kind": review|fix|check, "of": ref}
    return data


def _save(data: dict) -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(FILE)


def kind(ref: str) -> str:
    """"review", "fix" or "check" for a ticket the chain made, else ""."""
    return _load()["tickets"].get(ref, {}).get("kind", "")


def changed_code(project: str, ref: str) -> list[str]:
    """Code files the ticket's commits touched, in any of the project's git repos ("repo/path"). Workers put the
    ticket ref in their branch and commit messages (their git rules), so `git log --grep` finds the work."""
    out: list[str] = []
    seen_roots: set[Path] = set()
    for d in project_dirs(project):
        try:
            root = Path(subprocess.run(["git", "-C", str(d), "rev-parse", "--show-toplevel"], capture_output=True,
                                       text=True, timeout=20, check=True).stdout.strip())
            if root in seen_roots:
                continue
            seen_roots.add(root)
            log_out = subprocess.run(["git", "-C", str(root), "log", "--all", "--no-merges", f"--grep={ref}",
                                      "--name-only", "--format="], capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        for line in dict.fromkeys(log_out.splitlines()):
            if line.strip() and Path(line).suffix.lower() in CODE_EXT:
                out.append(f"{root.name}/{line.strip()}")
    return list(dict.fromkeys(out))


def verdict(result: str) -> tuple[str, str]:
    """("clean"|"problems"|"", findings text) from a reviewer's final result; "" when it gave no verdict."""
    found = list(_VERDICT.finditer(result or ""))
    if not found:
        return "", ""
    m = found[-1]
    return m.group(1).lower(), result[m.end():].strip()


def silent(card, result: str) -> bool:
    """True for a clean automatic review or check: Sanjar gets no message about it."""
    return kind(card.ref) in ("review", "check") and verdict(result)[0] == "clean"


def _review_text(card, files: list[str], whole: bool) -> str:
    listed = "\n".join(f"- {f}" for f in files[:MAX_LISTED]) + (f"\n- ...and {len(files) - MAX_LISTED} more" if len(files) > MAX_LISTED else "")
    folders = ", ".join(str(d) for d in project_dirs(card.project))
    parts = [
        f"Automatic background review of ticket {card.ref} \"{card.title}\" (Done), project {card.project}.",
        f"Project folders: {folders}",
        f"Code files it changed (find the work with `git log --all --grep={card.ref} -p`):\n{listed}",
        "Review the code (readable, no needless duplication, fits the project's style) and where the files were put "
        "(right folder, no ever-growing flat folder, no mixed concerns).",
    ]
    if whole:
        parts.append("This is this project's FIRST review: also review the whole folder structure of the project "
                     "folders above (count files per folder, name the flat or mixed folders, propose a grouping).")
    parts.append(_VERDICT_RULES)
    return "\n\n".join(parts)


_VERDICT_RULES = (
    "How to finish (a program reads it; do not file any ticket yourself, do not edit code):\n"
    "- Nothing wrong: end with the single line `VERDICT: CLEAN` and nothing after it. Sanjar is told nothing.\n"
    "- Problems: end with the line `VERDICT: PROBLEMS`, then one `- ` bullet per problem as `path/to/file: what to "
    "change`, most important first, only things a Programmer can fix and you checked in the real files. A program files "
    "the fix ticket for a Programmer from those bullets.")


def _check_text(card, fix_of: str) -> str:
    return (f"Automatic ONE check of fix ticket {card.ref} \"{card.title}\" (Done), project {card.project}: it fixed "
            f"the problems of review {fix_of}. Look at its commits (`git log --all --grep={card.ref} -p`) and check "
            "the listed problems are fixed and nothing new is wrong with the changed files.\n\n"
            "This is the LAST step of the chain: if something is still wrong, do NOT ask for another fix; list it in "
            "your report as `VERDICT: PROBLEMS` bullets and it ends there.\n\n" + _VERDICT_RULES)


async def _queue(project: str, title: str, text: str, emp: str, data: dict, kind_: str, of: str):
    t = await board.add_ticket(project, title, text, "the automatic code review", queued=True, employee=emp)
    data["tickets"][t.ref] = {"kind": kind_, "of": of}
    _save(data)
    log.info("%s: queued %s ticket %s for %s", of, kind_, t.ref, emp)
    return t


async def after_done(card, result: str, changed=changed_code):
    """Called after a ticket's Done result was sent to Sanjar. Queues at most one follow-up. Returns it or None."""
    data = _load()
    k = data["tickets"].get(card.ref, {}).get("kind", "")
    if k == "check":
        return None                                   # the end of the chain
    if k == "review":
        v, findings = verdict(result)
        if v != "problems" or not re.search(r"^\s*[-*]\s+\S", findings, re.M):
            return None
        text = (f"Fix ticket from the automatic code review {card.ref} \"{card.title}\" (project {card.project}). "
                "Fix exactly these problems (files and what to change), keep the changes small and tested, put the "
                f"ticket ref in your commit messages. Do not refactor anything else.\n\n{findings}\n\n"
                "The Code Reviewer will check this once; that check is the end, no further fix tickets.")
        return await _queue(card.project, f"Fix review findings: {card.title}"[:200], text, BUILDER, data, "fix", card.ref)
    if k != "fix" and (card.employee == REVIEWER or card.ref in data["reviewed"]):
        return None                                   # a hand-assigned reviewer ticket, or already reviewed
    if project_stopped(card.project) or not employees.get(REVIEWER):
        return None
    files = changed(card.project, card.ref)
    if not files:
        return None                                   # no new code, no review
    if k == "fix":
        return await _queue(card.project, f"Check the fix: {card.title}"[:200], _check_text(card, data["tickets"][card.ref]["of"]), REVIEWER,
                            data, "check", card.ref)
    whole = card.project not in data["structure_done"]
    if whole:
        data["structure_done"].append(card.project)
    t = await _queue(card.project, f"Review: {card.title}"[:200], _review_text(card, files, whole), REVIEWER, data,
                     "review", card.ref)
    data["reviewed"][card.ref] = t.ref
    _save(data)
    return t
