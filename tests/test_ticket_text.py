"""Ticket 4e758a81: Jarvis pasted Sanjar's words into tickets, so a worker who can't see the chat got a vague line.
Root cause: the chat prompt and the tools' only text field (my_words) told it to. Now a ticket opens with Jarvis's
interpretation, its guesses are marked, and his message is a reference line at the bottom."""
import asyncio
from types import SimpleNamespace as NS

import pytest

from core import board, brain, config, grants, localboard, origin, runner, tickettext, tools

VAGUE = "it's still doing it, same as before, fix"
CLEAR = {"request": "Stop the Updates badge from staying after he reads the message inside the chat itself.",
         "limits": "Don't change the notification sound.",
         "done_when": "Opening the chat clears the badge on the phone and the website.",
         "assumptions": "He means the same badge as in the last ticket."}


@pytest.fixture
def server(monkeypatch, tmp_path):
    monkeypatch.setattr(localboard, "_ready", set())
    monkeypatch.setitem(config.PROJECTS, "Badge App", {"folders": [], "local": True})
    monkeypatch.setattr(board, "boards", lambda: {"Badge App": "local"})
    monkeypatch.setattr(origin, "FILE", tmp_path / "ticket_origin.json")
    monkeypatch.setattr(grants, "GRANTS", tmp_path / "grants.json")
    monkeypatch.setattr(tools, "project_stopped", lambda p: "")
    tools.hooks.runner = NS(current={})
    return tools.make_server("Telegram")


def call(server, name, **args):
    return str(asyncio.run(server.call_tool(name, args)))


def add(server, **args):
    return call(server, "add_task", project="Badge App", task="Badge stays", **args)


def only_ticket():
    t, = localboard.tickets("Badge App")
    return t, localboard.details(t.ref)


def test_vague_message_becomes_a_ticket_that_stands_on_its_own(server):
    assert "Added ticket" in add(server, **CLEAR, original_message=VAGUE)
    t, d = only_ticket()
    assert t.jarvis == "Queued"
    assert d["text"].split("\n\n") == [
        CLEAR["request"],
        f"Limits he set: {CLEAR['limits']}",
        f"Done when: {CLEAR['done_when']}",
        f"Assumed by Jarvis, NOT said by Sanjar: {CLEAR['assumptions']}",
        f"Sanjar's original message (Telegram), for reference only: \"{VAGUE}\""]


def test_empty_parts_are_left_out(server):
    add(server, request="Restart Jarvis when it's idle.", done_when="Jarvis is back online.")
    assert only_ticket()[1]["text"] == "Restart Jarvis when it's idle.\n\nDone when: Jarvis is back online."


@pytest.mark.parametrize("args", [
    {"request": VAGUE.upper() + "!", "done_when": "fixed", "original_message": VAGUE},
    {"request": " ", "done_when": "fixed"},
    {"request": "Fix the badge.", "done_when": ""},
])
def test_pasted_or_empty_requests_are_not_filed(server, args):
    assert "Nothing filed" in add(server, **args)
    assert localboard.tickets("Badge App") == []


def test_follow_up_and_answer_open_with_the_interpretation(server):
    add(server, **CLEAR)
    t, _ = only_ticket()
    base = {"project": "Badge App", "ticket": t.ref}
    assert "Nothing filed" in call(server, "add_to_ticket", **base, request="website too", original_message="Website too")
    call(server, "add_to_ticket", **base, request="Clear the badge on the website as well.", original_message="website too")
    assert "Nothing filed" in call(server, "answer_task", ticket_ref=t.ref, answer="the second", original_message="the second")
    call(server, "answer_task", ticket_ref=t.ref, answer="Use the red badge.", original_message="the second")
    call(server, "answer_task", ticket_ref=t.ref, answer="Keep the old size.", by_jarvis=True)
    assert [e["line"] for e in localboard.details(t.ref)["log"]] == [
        "Sanjar added (Telegram): Clear the badge on the website as well.\n"
        "Sanjar's original message (Telegram), for reference only: \"website too\"",
        "Sanjar answered (Telegram): Use the red badge.\n"
        "Sanjar's original message (Telegram), for reference only: \"the second\"",
        "Sanjar answered (Jarvis, on his behalf): Keep the old size."]
    assert localboard.get(t.ref).note == "Jarvis's answer: Keep the old size."


def test_permission_is_kept_in_his_exact_words(server):
    add(server, **CLEAR)
    t, _ = only_ticket()
    call(server, "allow_push_to_main", ticket_ref=t.ref, sanjar_words="ha, mayli, push qil mainga")
    assert grants._load()[t.ref][grants.PUSH_MAIN]["words"] == "ha, mayli, push qil mainga"
    assert localboard.details(t.ref)["log"][-1]["line"].endswith("ha, mayli, push qil mainga")


def test_brain_and_worker_are_told_how_it_works(server, tmp_path):
    prompt = brain.base_prompt()
    assert "my_words" not in prompt and "interpreter between him and the workers" in prompt
    schemas = {t.name: t for t in asyncio.run(server.list_tools())}
    add_task = str(schemas["add_task"])
    assert "my_words" not in add_task and "exactly as he typed" in add_task
    add(server, **CLEAR)
    assert tickettext.READING_NOTE in runner._worker_prompt(only_ticket()[0], tmp_path)
    assert "Jarvis's interpretation" in runner.added_prompt(["Sanjar added (the app): x"])


def test_a_ticket_he_typed_in_the_app_says_so():
    assert tickettext.typed_by_him(" dark mode ", "the app") == "Typed by Sanjar himself (the app): dark mode"
    assert tickettext.typed_by_him("", "the app") == ""


def test_notion_ticket_keeps_a_long_text_whole(monkeypatch):
    sent = {}

    async def post(url, json):
        sent.update(json)
        return NS(raise_for_status=lambda: None, json=lambda: {})

    async def schema(db):
        return {"title": "Name"}

    async def no_status(db, stage):
        return None

    monkeypatch.setattr(board.localboard, "is_local", lambda p: False)
    monkeypatch.setattr(board.ghboard, "is_gh", lambda p: False)
    monkeypatch.setattr(board, "boards", lambda: {"N": "db"})
    monkeypatch.setattr(board, "_schema", schema)
    monkeypatch.setattr(board, "_status_value", no_status)
    monkeypatch.setattr(board, "_http", NS(post=post))
    monkeypatch.setattr(board, "_remember", lambda p, page: page)
    asyncio.run(board.add_ticket("N", "T", "a" * 4000 + "\n\nDone when: b", "Telegram"))
    texts = [b["paragraph"]["rich_text"][0]["text"]["content"] for b in sent["children"]]
    assert texts == ["a" * 1900, "a" * 1900, "a" * 200, "Done when: b"]
