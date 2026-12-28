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
            ref = text.split("ticket_ref ")[1].split()[0]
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
    assert f"ticket_ref {t.ref}" in seen[-1] and "Which logo: red or blue?" in seen[-1]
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
