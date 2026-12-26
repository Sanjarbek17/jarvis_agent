import asyncio
import json

from core import board, ghboard, localboard


def _setup_gh(monkeypatch, tmp_path, handler):
    monkeypatch.setattr(ghboard, "SAVED", tmp_path / "ghboard_cache")
    monkeypatch.setattr(ghboard, "NOTES", tmp_path / "gh_notes.json")
    monkeypatch.setattr(ghboard, "_cache", {})
    monkeypatch.setattr(ghboard, "_fields", {})
    monkeypatch.setattr(ghboard, "_labels_ready", set())
    monkeypatch.setattr(ghboard, "_backoff", {})
    monkeypatch.setattr(ghboard, "_item_ids", {})
    monkeypatch.setattr(ghboard, "_recent_added", {})
    monkeypatch.setattr(ghboard, "projects", lambda: {
        "Language Teacher": {"repo": "owner/repo", "owner": "owner", "project": 4, "prefix": "aet"}
    })
    monkeypatch.setattr(ghboard, "_gh", handler)


def _item(num: int, title: str, status: str = "Todo", labels: list[str] | None = None, sprint: str = "") -> dict:
    return {
        "id": f"PVTI_{num}",
        "status": status,
        "labels": labels or [],
        "sprint": sprint,
        "order": num,
        "content": {
            "type": "Issue",
            "number": num,
            "repository": "owner/repo",
            "title": title,
            "url": f"https://github.com/owner/repo/issues/{num}",
        },
    }


def _field_and_view_responses(cmd: tuple[str, ...]) -> str | None:
    if cmd[:2] == ("project", "field-list"):
        return json.dumps({"fields": [{
            "id": "F_STATUS",
            "name": "Status",
            "options": [
                {"id": "OPT_TODO", "name": "Todo"},
                {"id": "OPT_DOING", "name": "In Progress"},
                {"id": "OPT_DONE", "name": "Done"},
            ],
        }]})
    if cmd[:2] == ("project", "view"):
        return json.dumps({"id": "PVT_4"})
    return None


def test_add_ticket_succeeds_when_item_list_lags_behind_item_add(monkeypatch, tmp_path):
    lagging = True
    board_items = [_item(61, "Old ticket", "Done", ["jarvis:done"])]

    async def gh(*args, check=True):
        if resp := _field_and_view_responses(args):
            return resp
        if args[:2] == ("label", "create"):
            return ""
        if args[:2] == ("issue", "create"):
            return "https://github.com/owner/repo/issues/62\n"
        if args[:2] == ("project", "item-list"):
            items = board_items if lagging else [*board_items, _item(62, "New PoC", "Todo", ["jarvis:queued"], "S4")]
            return json.dumps({"items": items, "totalCount": len(items)})
        if args[:2] == ("project", "item-add"):
            return json.dumps({"id": "PVTI_62"})
        if args[:2] == ("project", "item-edit"):
            return ""
        raise AssertionError(f"unexpected gh call: {args}")

    _setup_gh(monkeypatch, tmp_path, gh)

    async def run():
        t = await ghboard.add_ticket("Language Teacher", "New PoC", "Sanjar's words", queued=True)
        assert t.ref == "aet-62"
        assert t.page_id == "gh:owner/repo#62"
        assert t.status == "Todo"
        assert t.jarvis == "Queued"
        assert t.url == "https://github.com/owner/repo/issues/62"

        # Even if item-list is still lagging right after add_ticket, tickets() keeps the new ticket visible.
        fresh_lagging = await ghboard.tickets("Language Teacher", fresh=True)
        assert [x.ref for x in fresh_lagging] == ["aet-61", "aet-62"]

        # Once GitHub catches up, the live item replaces the temporary entry without duplicating it.
        nonlocal lagging
        lagging = False
        fresh_synced = await ghboard.tickets("Language Teacher", fresh=True)
        assert [x.ref for x in fresh_synced] == ["aet-61", "aet-62"]
        assert fresh_synced[1].sprint == "S4"
        assert not ghboard._recent_added

    asyncio.run(run())


def test_add_ticket_updates_populated_cache_immediately(monkeypatch, tmp_path):
    board_items = [_item(61, "Old ticket", "Done", ["jarvis:done"])]

    async def gh(*args, check=True):
        if resp := _field_and_view_responses(args):
            return resp
        if args[:2] == ("label", "create"):
            return ""
        if args[:2] == ("project", "item-list"):
            return json.dumps({"items": board_items, "totalCount": len(board_items)})
        if args[:2] == ("issue", "create"):
            return "https://github.com/owner/repo/issues/62\n"
        if args[:2] == ("project", "item-add"):
            return json.dumps({"id": "PVTI_62"})
        if args[:2] == ("project", "item-edit"):
            return ""
        raise AssertionError(f"unexpected gh call: {args}")

    _setup_gh(monkeypatch, tmp_path, gh)
    monkeypatch.setattr(board, "PROJECTS", {
        "Language Teacher": {"github": {"repo": "owner/repo", "owner": "owner", "project": 4, "prefix": "aet"}}
    })
    monkeypatch.setattr(board, "reload_projects", lambda: False)
    monkeypatch.setattr(localboard, "PROJECTS", board.PROJECTS)
    monkeypatch.setattr(localboard, "reload_projects", lambda: False)

    async def run():
        await ghboard.tickets("Language Teacher")   # populate cache first
        t = await ghboard.add_ticket("Language Teacher", "Queued task", "body", queued=True)
        queued = await board.queued()             # uses cached tickets without waiting 120 s
        assert [x.ref for x in queued] == [t.ref]

    asyncio.run(run())


def test_tickets_and_item_id_fetch_all_items_past_item_limit(monkeypatch, tmp_path):
    all_items = [_item(1, "One"), _item(2, "Two"), _item(3, "Three")]
    limits_seen = []

    async def gh(*args, check=True):
        if resp := _field_and_view_responses(args):
            return resp
        if args[:2] == ("project", "item-list"):
            limit = int(args[args.index("--limit") + 1])
            limits_seen.append(limit)
            return json.dumps({"items": all_items[:limit], "totalCount": len(all_items)})
        if args[:2] == ("project", "item-edit"):
            return ""
        raise AssertionError(f"unexpected gh call: {args}")

    _setup_gh(monkeypatch, tmp_path, gh)
    monkeypatch.setattr(ghboard, "ITEM_LIMIT", "2")

    async def run():
        rows = await ghboard.tickets("Language Teacher")
        assert [x.ref for x in rows] == ["aet-1", "aet-2", "aet-3"]
        assert limits_seen == [2, 3]

        ghboard._item_ids.clear()
        assert await ghboard.set_status("Language Teacher", 3, "In Progress") is True
        assert ghboard._item_ids["Language Teacher"][3] == "PVTI_3"

    asyncio.run(run())


def test_set_status_clears_stale_item_id_and_retries(monkeypatch, tmp_path):
    edits = []

    async def no_sleep(_):
        pass

    async def gh(*args, check=True):
        if resp := _field_and_view_responses(args):
            return resp
        if args[:2] == ("project", "item-edit"):
            item_id = args[args.index("--id") + 1]
            edits.append(item_id)
            if item_id == "STALE_ID":
                raise RuntimeError("gh project item-edit: item not found")
            return ""
        if args[:2] == ("project", "item-list"):
            return json.dumps({"items": [_item(10, "Ten")], "totalCount": 1})
        raise AssertionError(f"unexpected gh call: {args}")

    _setup_gh(monkeypatch, tmp_path, gh)
    monkeypatch.setattr(ghboard.asyncio, "sleep", no_sleep)
    ghboard._item_ids["Language Teacher"] = {10: "STALE_ID"}

    assert asyncio.run(ghboard.set_status("Language Teacher", 10, "In Progress")) is True
    assert edits == ["STALE_ID", "PVTI_10"]
    assert ghboard._item_ids["Language Teacher"][10] == "PVTI_10"


def test_update_and_clear_jarvis_sync_cached_and_recent_tickets(monkeypatch, tmp_path):
    async def gh(*args, check=True):
        if resp := _field_and_view_responses(args):
            return resp
        if args[:2] == ("label", "create"):
            return ""
        if args[:2] == ("issue", "create"):
            return "https://github.com/owner/repo/issues/62\n"
        if args[:2] == ("project", "item-list"):
            return json.dumps({"items": [], "totalCount": 0})
        if args[:2] == ("project", "item-add"):
            return json.dumps({"id": "PVTI_62"})
        if args[:2] in (("project", "item-edit"), ("issue", "edit"), ("issue", "reopen")):
            return ""
        raise AssertionError(f"unexpected gh call: {args}")

    _setup_gh(monkeypatch, tmp_path, gh)

    async def run():
        t = await ghboard.add_ticket("Language Teacher", "New PoC", "body", queued=True)
        await ghboard.update(t, jarvis="Working", note="started", stage="doing")
        rows = await ghboard.tickets("Language Teacher", fresh=True)
        assert len(rows) == 1
        assert (rows[0].jarvis, rows[0].status, rows[0].note) == ("Working", "In Progress", "started")

        await ghboard.clear_jarvis(rows[0], "paused")
        cached = await ghboard.tickets("Language Teacher")
        assert (cached[0].jarvis, cached[0].note) == ("", "paused")

    asyncio.run(run())


def test_waiting_state_has_label_and_round_trips(monkeypatch, tmp_path):
    calls = []

    async def gh(*args, check=True):
        calls.append(args)
        return ""

    _setup_gh(monkeypatch, tmp_path, gh)
    t = board.Ticket(page_id="gh:owner/repo#7", ref="x-7", project="Language Teacher", title="t",
                     status="", jarvis="", note="", sprint="", url="", edited="")

    asyncio.run(ghboard.update(t, jarvis="Waiting", note="waiting for restart"))
    edit = next(c for c in calls if c[:2] == ("issue", "edit"))
    assert edit[edit.index("--add-label") + 1] == "jarvis:waiting"
    assert "jarvis:waiting" not in edit[edit.index("--remove-label") + 1]
    assert ghboard.STATE_OF["jarvis:waiting"] == "Waiting"
    assert ("label", "create", "jarvis:waiting") == next(c for c in calls if c[:2] == ("label", "create") and c[2] == "jarvis:waiting")[:3]
