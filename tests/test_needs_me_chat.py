"""Ticket 4a33b149: a "Needs me" ticket shows its question first and leads to the chat it was filed from; an answer
sent there (with the ticket's ref) is told to Jarvis, who records it with answer_task and queues the ticket again."""
import asyncio

import pytest
from starlette.testclient import TestClient

from core import appserver, board, config, localboard, origin, tools

AUTH = {"Authorization": "Bearer home-token"}


@pytest.fixture
def app(tmp_path, monkeypatch, sign_in):
    monkeypatch.setattr(appserver, "CHATS", tmp_path / "chats")
    monkeypatch.setattr(appserver, "SESSIONS", tmp_path / "sessions.json")
    monkeypatch.setattr(localboard, "_ready", set())
    monkeypatch.setitem(config.PROJECTS, "Jarvis App", {"folders": [], "local": True})
    monkeypatch.setattr(board, "boards", lambda: {"Jarvis App": "local"})
    monkeypatch.setattr(origin, "FILE", tmp_path / "ticket_origin.json")
    sign_in("home-token")
    seen = []

    class FakeBrain:
        session_id = "s"
        lock = asyncio.Lock()

        async def reply(self, text):
            seen.append(text)
            # what the real brain does on that line: record the answer on the ticket
            ref = text.split("ticket_ref is ")[1].split(".")[0]
            await tools.make_server("Telegram").call_tool("answer_task", {
                "ticket_ref": ref, "answer": "Use the blue logo.", "original_message": "blue"})
            return "Noted."

    monkeypatch.setattr(appserver, "_brain", lambda chat: FakeBrain())
    return TestClient(appserver.app), seen


def test_question_chat_and_answer_end_to_end(app):
    client, seen = app
    filed = client.post("/api/chats", json={"project": "Jarvis App"}, headers=AUTH).json()["id"]
    other = client.post("/api/chats", json={"project": "Jarvis App"}, headers=AUTH).json()["id"]   # newer chat
    t = localboard.add_ticket("Jarvis App", "Pick a logo", "", queued=False)
    localboard.set_fields(t.ref, jarvis="Needs me", note="Which logo: red or blue?")
    origin.set(t.ref, {"channel": "app", "chat": filed})

    shown = client.get(f"/api/tickets/{t.ref}", headers=AUTH).json()["ticket"]
    assert shown["question"] == "Which logo: red or blue?"
    assert shown["chat"] == filed != other                     # the chat it was filed from, not the newest

    r = client.post(f"/api/chats/{filed}/messages", json={"text": "blue", "ticket": t.ref}, headers=AUTH)
    assert r.status_code == 200
    assert f"{t.ref}" in seen[-1] and "Which logo: red or blue?" in seen[-1]
    after = localboard.get(t.ref)
    assert after.jarvis == "Queued" and "Use the blue logo." in after.note
    assert any("Sanjar answered" in e["line"] for e in localboard.details(t.ref)["log"])


def test_no_known_chat_falls_back_to_the_projects_chat_and_other_tickets_have_none(app):
    client, _ = app
    latest = client.post("/api/chats", json={"project": "Jarvis App"}, headers=AUTH).json()["id"]
    t = localboard.add_ticket("Jarvis App", "Old ticket", "", queued=False)
    localboard.set_fields(t.ref, jarvis="Needs me", note="Which one?")
    assert client.get(f"/api/tickets/{t.ref}", headers=AUTH).json()["ticket"]["chat"] == latest
    localboard.set_fields(t.ref, jarvis="Queued")
    plain = client.get(f"/api/tickets/{t.ref}", headers=AUTH).json()["ticket"]
    assert "chat" not in plain and "question" not in plain


# --- ticket 4a33b149, second round: the answer is shown on the message, and every kind of answer closes the ticket ---

def _brain_doing(monkeypatch, seen, tool, args=None):
    class Brain:
        session_id = "s"
        lock = asyncio.Lock()

        async def reply(self, text):
            seen.append(text)
            ref = text.split("ticket_ref is ")[1].split(".")[0] if "ticket_ref is " in text else \
                text.split("- ")[1].split(" ")[0]
            await tools.make_server("Telegram").call_tool(tool, {"ticket_ref": ref, **(args or {})})
            return "Understood."
    monkeypatch.setattr(appserver, "_brain", lambda chat: Brain())


def _needs_me(client, title="Pick a logo"):
    chat = client.post("/api/chats", json={"project": "Jarvis App"}, headers=AUTH).json()["id"]
    t = localboard.add_ticket("Jarvis App", title, "", queued=False)
    localboard.set_fields(t.ref, jarvis="Needs me", note="Which logo?")
    origin.set(t.ref, {"channel": "app", "chat": chat})
    return chat, t


def test_sent_answer_keeps_the_ticket_and_question(app):
    client, _ = app
    chat, t = _needs_me(client)
    client.post(f"/api/chats/{chat}/messages", json={"text": "blue", "ticket": t.ref}, headers=AUTH)
    mine = [m for m in client.get(f"/api/chats/{chat}/messages", headers=AUTH).json() if m["role"] == "me"][-1]
    assert mine["ticket"] == {"ref": t.ref, "title": "Pick a logo", "question": "Which logo?"}


def test_not_needed_drops_and_already_done_marks_done(app, monkeypatch):
    client, seen = app
    for tool, args, want in (("drop_ticket", {"reason": "not needed"}, "Dropped"),
                             ("mark_done", {"reason": "he did it"}, "Done")):
        _brain_doing(monkeypatch, seen, tool, args)
        chat, t = _needs_me(client, tool)
        client.post(f"/api/chats/{chat}/messages", json={"text": "x", "ticket": t.ref}, headers=AUTH)
        after = localboard.get(t.ref)
        assert after.jarvis != "Needs me" and (after.status == want or after.jarvis == want), (tool, after)
        assert "drop_ticket" in seen[-1] and "mark_done" in seen[-1]


def test_answer_without_the_bar_still_reaches_the_waiting_ticket(app, monkeypatch):
    client, seen = app
    _brain_doing(monkeypatch, seen, "drop_ticket", {"reason": "not needed"})
    chat, t = _needs_me(client)
    client.post(f"/api/chats/{chat}/messages", json={"text": "no need"}, headers=AUTH)     # no ticket ref sent
    assert t.ref in seen[-1] and "Which logo?" in seen[-1]
    assert localboard.get(t.ref).jarvis != "Needs me"


def test_message_resumed_after_a_restart_keeps_its_ticket(app, monkeypatch):
    client, seen = app
    chat, t = _needs_me(client)
    loaded = appserver.load_chat(chat)
    loaded["messages"].append({"role": "me", "text": "blue", "ts": 1.0, "ticket": {"ref": t.ref}})
    asyncio.run(appserver._resume_one(loaded, loaded["messages"][-1]))
    assert f"ticket_ref is {t.ref}" in seen[-1] or f"ticket_ref {t.ref}" in seen[-1]
