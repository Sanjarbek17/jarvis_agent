import json
import sys
from pathlib import Path

from core import localboard

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import gh_to_local as g  # noqa: E402


def test_issue_to_row_maps_open_done_dropped_and_working():
    repo = "Sanjarbek17/uzbek-english-speaking-teacher"
    notes = {
        f"gh:{repo}#10": {"jarvis": "Done", "note": "merged"},
        f"gh:{repo}#44": {"jarvis": "", "note": "dropped: Project stopped"},
        f"gh:{repo}#62": {"jarvis": "Working", "note": "rendering"},
    }
    # Open issue in Todo with sprint from project item
    r32 = g.issue_to_row(
        "Language Teacher", repo, "aet",
        {"number": 32, "title": "[40] Helpers", "state": "OPEN", "labels": [], "body": "scope",
         "createdAt": "2026-11-01T00:00:00Z", "updatedAt": "2026-11-02T00:00:00Z",
         "url": f"https://github.com/{repo}/issues/32"},
        {"status": "Todo", "sprint": "R2 backlog"}, notes,
    )
    assert (r32["ref"], r32["status"], r32["jarvis"], r32["sprint"]) == ("aet-32", "To do", "", "R2 backlog")

    # Open issue in GitHub that is already Done on Project + jarvis:done label
    r10 = g.issue_to_row(
        "Language Teacher", repo, "aet",
        {"number": 10, "title": "[10] Grammar", "state": "OPEN",
         "labels": [{"name": "jarvis:done"}], "body": "",
         "createdAt": "2026-11-01T00:00:00Z", "updatedAt": "2026-11-02T00:00:00Z"},
        {"status": "Done", "sprint": "S2"}, notes,
    )
    assert (r10["status"], r10["jarvis"], r10["note"]) == ("Done", "Done", "merged")

    # Closed dropped issue whose Project status stayed In Progress
    r44 = g.issue_to_row(
        "Language Teacher", repo, "aet",
        {"number": 44, "title": "Videos", "state": "CLOSED", "labels": [], "body": "",
         "createdAt": "2026-11-05T00:00:00Z", "updatedAt": "2026-12-03T00:00:00Z",
         "comments": [{"body": "**Jarvis:** Dropped: Project stopped"}]},
        {"status": "In Progress"}, notes,
    )
    assert (r44["status"], r44["jarvis"]) == ("Dropped", "")

    # Open issue without project status uses sprint:* label fallback
    r53 = g.issue_to_row(
        "Language Teacher", repo, "aet",
        {"number": 53, "title": "[30.1] Reboot", "state": "OPEN",
         "labels": [{"name": "sprint:S4"}], "body": "",
         "createdAt": "2026-11-10T00:00:00Z", "updatedAt": "2026-11-10T00:00:00Z"},
        None, notes,
    )
    assert (r53["status"], r53["sprint"]) == ("To do", "S4")

    # Active working issue
    r62 = g.issue_to_row(
        "Language Teacher", repo, "aet",
        {"number": 62, "title": "PoC video", "state": "OPEN",
         "labels": [{"name": "jarvis:working"}], "body": "req",
         "createdAt": "2026-12-13T16:20:00Z", "updatedAt": "2026-12-13T16:20:00Z"},
        {"status": "In Progress"}, notes,
    )
    assert (r62["ref"], r62["status"], r62["jarvis"]) == ("aet-62", "In progress", "Working")


def test_copy_board_and_switch(monkeypatch, tmp_path):
    repo = "Sanjarbek17/uzbek-english-speaking-teacher"
    pfile = tmp_path / "projects.json"
    pfile.write_text(json.dumps({
        "Language Teacher": {
            "about": "Reusable AI language-teacher template. Tickets are GitHub Issues on GitHub Project #4 (ref aet-<issue number>), Notion only mirrors them",
            "folders": ["agi/projects/ai_english_teacher"],
            "github": {"repo": repo, "owner": "Sanjarbek17", "project": 4, "prefix": "aet"},
            "auto_answer": True,
            "host": "namangan",
        }
    }))
    projects = json.loads(pfile.read_text())
    monkeypatch.setattr(g, "PROJECTS", projects)
    monkeypatch.setattr(g, "PROJECTS_FILE", pfile)
    monkeypatch.setattr(g, "reload_projects", lambda: False)
    monkeypatch.setattr(g.ghboard, "_notes", lambda: {f"gh:{repo}#62": {"jarvis": "Done", "note": "video sent"}})

    issues = [
        {"number": 46, "title": "[31.1] Backups", "state": "OPEN", "labels": [], "body": "copy off server",
         "createdAt": "2026-11-10T00:00:00Z", "updatedAt": "2026-11-10T00:00:00Z",
         "url": f"https://github.com/{repo}/issues/46", "comments": []},
        {"number": 62, "title": "PoC video", "state": "CLOSED", "labels": [{"name": "jarvis:done"}],
         "body": "make video", "createdAt": "2026-12-13T16:20:00Z", "updatedAt": "2026-12-13T16:25:00Z",
         "url": f"https://github.com/{repo}/issues/62",
         "comments": [{"body": "**Jarvis:** Jarvis Done: video sent", "createdAt": "2026-12-13T16:25:00Z",
                       "author": {"login": "Sanjarbek17"}}]},
    ]
    proj_items = {"items": [
        {"status": "Todo", "sprint": "S4", "content": {"type": "Issue", "number": 46}},
        {"status": "Done", "sprint": "", "content": {"type": "Issue", "number": 62}},
    ]}
    monkeypatch.setattr(g, "_gh_json", lambda *a: issues if a[0] == "issue" else proj_items)

    assert g.run("Language Teacher", want_switch=True) is True
    # Re-running copy_board is idempotent (no duplicate log lines)
    g.copy_board("Language Teacher", projects["Language Teacher"]["github"])

    t46 = localboard.get("aet-46")
    t62 = localboard.get("aet-62")
    assert t46 is not None and t46.status == "To do" and t46.sprint == "S4"
    assert t62 is not None and t62.status == "Done" and t62.jarvis == "Done" and t62.note == "video sent"
    assert [e["line"] for e in localboard.details("aet-62")["log"]] == ["Jarvis Done: video sent"]

    updated = json.loads(pfile.read_text())["Language Teacher"]
    assert updated["local"] is True
    assert "github" not in updated
    assert "GitHub" not in updated["about"]
    assert updated["auto_answer"] is True and updated["host"] == "namangan"


def test_inflight_gh_ticket_writes_to_local_after_switch(monkeypatch):
    import asyncio
    from core import board

    repo = "Sanjarbek17/uzbek-english-speaking-teacher"
    monkeypatch.setattr(board, "PROJECTS", {"Language Teacher": {"local": True}})
    monkeypatch.setattr(board, "reload_projects", lambda: False)
    monkeypatch.setattr(localboard, "PROJECTS", board.PROJECTS)
    monkeypatch.setattr(localboard, "reload_projects", lambda: False)
    monkeypatch.setattr(board.ghboard, "PROJECTS", board.PROJECTS)
    monkeypatch.setattr(board.ghboard, "reload_projects", lambda: False)

    localboard.copy_ticket({
        "ref": "aet-62", "project": "Language Teacher", "title": "PoC video",
        "body": "req", "status": "In progress", "jarvis": "Working", "note": "",
        "sprint": "", "due": "", "notion_url": f"https://github.com/{repo}/issues/62",
        "created": "2026-12-13T16:20:00Z", "edited": "2026-12-13T16:20:00Z",
    })
    stale_gh_card = board.Ticket(
        page_id=f"gh:{repo}#62", ref="aet-62", project="Language Teacher",
        title="PoC video", status="In Progress", jarvis="Working", note="",
        sprint="", url=f"https://github.com/{repo}/issues/62",
    )

    async def run():
        await board.update(stale_gh_card, jarvis="Done", note="finished video", stage="done")
        await board.append_log(stale_gh_card.page_id, ["Result: sent MP4"])

    asyncio.run(run())
    migrated = localboard.get("aet-62")
    assert (migrated.status, migrated.jarvis, migrated.note) == ("Done", "Done", "finished video")
    assert [e["line"] for e in localboard.details("aet-62")["log"]] == ["Result: sent MP4"]

