#!/usr/bin/env python
"""Copy a project's GitHub Issues / Project board to Jarvis's local board; with --switch, make that the real board.

    .venv/bin/python scripts/gh_to_local.py <project>            # copy; safe to run again
    .venv/bin/python scripts/gh_to_local.py <project> --switch   # copy, then switch config/projects.json to local

GitHub itself isn't changed. Existing issue numbers become refs ``<prefix>-<number>`` (e.g. ``aet-62``)
in ``var/state/boards.db``, preserving status, sprint, ``gh_notes.json`` notes, and issue comments as logs.
Refuses ``--switch`` while a ticket has ``jarvis == "Working"`` unless ``--force`` is given.
"""
import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from core import ghboard, localboard  # noqa: E402
from core.config import PROJECTS, PROJECTS_FILE, reload_projects  # noqa: E402

GITHUB_ABOUT_NOTE = re.compile(r"\s*Tickets are GitHub Issues[^.]*(?:\.[^.]*)?\.?")


def _gh_json(*args: str):
    out = subprocess.check_output([ghboard.GH, *args], text=True)
    return json.loads(out)


def _parse_ts(iso: str) -> float:
    if not iso:
        return 0.0
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def _label_names(issue: dict) -> list[str]:
    out = []
    for lbl in issue.get("labels") or []:
        name = lbl.get("name", "") if isinstance(lbl, dict) else str(lbl)
        if name:
            out.append(name)
    return out


def _sprint_from(issue: dict, item: dict) -> str:
    if sprint := (item.get("sprint") or "").strip():
        return sprint
    for lbl in _label_names(issue):
        if lbl.lower().startswith("sprint:"):
            return lbl.split(":", 1)[1].strip()
    return ""


def _status_and_jarvis(issue: dict, item: dict, note_entry: dict) -> tuple[str, str]:
    labels = _label_names(issue)
    jarvis_lbl = next((ghboard.STATE_OF[l] for l in labels if l in ghboard.STATE_OF), "")
    note_jarvis = (note_entry.get("jarvis") or "").strip()
    note_text = (note_entry.get("note") or "").strip()
    proj_status = (item.get("status") or "").strip()
    comments = issue.get("comments") or []
    state = (issue.get("state") or "").upper()

    is_dropped = state == "CLOSED" and (
        note_text.lower().startswith("dropped:")
        or any((c.get("body") or "").strip().startswith("**Jarvis:** Dropped:") for c in comments)
    )
    if is_dropped:
        return "Dropped", ""

    if state == "CLOSED":
        done_by_jarvis = jarvis_lbl == "Done" or note_jarvis == "Done" or proj_status.lower() == "done"
        return "Done", ("Done" if done_by_jarvis else "")

    if proj_status.lower() == "done" and (jarvis_lbl == "Done" or note_jarvis == "Done"):
        return "Done", "Done"

    jarvis = jarvis_lbl or note_jarvis
    low = proj_status.lower()
    if low in ("in progress", "doing"):
        status = localboard.STAGES["doing"]
    elif low == "done":
        status = localboard.STAGES["done"]
    elif low in ("todo", "to do", ""):
        status = localboard.STAGES["doing"] if jarvis == "Working" else localboard.STAGES["todo"]
    else:
        status = proj_status
    return status, jarvis


def issue_to_row(project: str, repo: str, prefix: str, issue: dict, item: dict | None, notes: dict) -> dict:
    item = item or {}
    num = int(issue["number"])
    page_id = f"gh:{repo}#{num}"
    note_entry = notes.get(page_id) or {}
    status, jarvis = _status_and_jarvis(issue, item, note_entry)
    return {
        "ref": f"{prefix}-{num}".lower(),
        "project": project,
        "title": (issue.get("title") or "")[:200],
        "body": issue.get("body") or "",
        "status": status,
        "jarvis": jarvis,
        "note": (note_entry.get("note") or "")[:1900],
        "sprint": _sprint_from(issue, item),
        "due": "",
        "notion_url": issue.get("url") or f"https://github.com/{repo}/issues/{num}",
        "created": issue.get("createdAt") or "",
        "edited": issue.get("updatedAt") or issue.get("createdAt") or "",
    }


def _sync_comments(ref: str, comments: list[dict]) -> None:
    if not comments:
        return
    existing = {e["line"] for e in localboard.details(ref)["log"]}
    rows = []
    for c in comments:
        body = (c.get("body") or "").strip()
        if not body:
            continue
        if body.startswith("**Jarvis:** "):
            line = body[len("**Jarvis:** "):].strip()
        else:
            author = ((c.get("author") or {}).get("login") or "").strip()
            line = f"[{author}] {body}" if author else body
        if line not in existing:
            rows.append((ref, _parse_ts(c.get("createdAt") or ""), line))
            existing.add(line)
    if rows:
        with localboard._db() as con:
            con.executemany("INSERT INTO log (ref, at, line) VALUES (?, ?, ?)", rows)


def copy_board(project: str, cfg: dict) -> list[dict]:
    repo = cfg["repo"]
    prefix = cfg["prefix"]
    issues = _gh_json(
        "issue", "list", "-R", repo, "--state", "all", "--limit", "500",
        "--json", "number,title,state,labels,body,createdAt,updatedAt,closedAt,url,comments",
    )
    proj_data = _gh_json(
        "project", "item-list", str(cfg["project"]), "--owner", cfg["owner"],
        "--format", "json", "--limit", "500",
    )
    items_by_num = {
        int(it["content"]["number"]): it
        for it in proj_data.get("items", [])
        if (it.get("content") or {}).get("number") is not None
    }
    notes = ghboard._notes()
    rows = []
    for issue in sorted(issues, key=lambda i: int(i["number"])):
        row = issue_to_row(project, repo, prefix, issue, items_by_num.get(int(issue["number"])), notes)
        localboard.copy_ticket(row)
        _sync_comments(row["ref"], issue.get("comments") or [])
        rows.append(row)
    print(f"{project}: {len(rows)} tickets copied", flush=True)
    return rows


def switch(project: str, projects_file: Path | None = None) -> None:
    target = projects_file or PROJECTS_FILE
    data = json.loads(target.read_text())
    entry = data[project]
    entry["local"] = True
    entry.pop("github", None)
    if about := entry.get("about"):
        cleaned = GITHUB_ABOUT_NOTE.sub("", about).strip()
        if cleaned and not cleaned.endswith("."):
            cleaned += "."
        entry["about"] = cleaned or about
    tmp = target.with_name(f".{target.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(target)
    (ghboard.SAVED / f"{project}.json").unlink(missing_ok=True)


def run(project: str, want_switch: bool, force: bool = False) -> bool:
    cfg = PROJECTS[project].get("github")
    if PROJECTS[project].get("local") or not cfg:
        print(f"{project}: nothing to do (already local, or no github board)")
        return True
    rows = copy_board(project, cfg)
    if not want_switch:
        return True
    working = [r["ref"] for r in rows if r["jarvis"] == "Working"]
    if working and not force:
        print(f"{project}: NOT switched, working ticket(s): {', '.join(working)}. Run again when done or pass --force.")
        return False
    switch(project)
    print(f"{project}: switched to the Jarvis local board")
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("project")
    ap.add_argument("--switch", action="store_true")
    ap.add_argument("--force", action="store_true", help="switch even if a ticket has jarvis=Working")
    a = ap.parse_args()
    reload_projects()
    if a.project not in PROJECTS:
        ap.error(f"unknown project {a.project!r}")
    return 0 if run(a.project, a.switch, force=a.force) else 1


if __name__ == "__main__":
    sys.exit(main())
