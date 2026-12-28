"""Ticket 66278e59: Approve / Decline buttons on Jarvis's reply to "do you understand?"."""
import asyncio

import pytest
from starlette.testclient import TestClient

from core import appserver

AUTH = {"Authorization": "Bearer home-token"}


@pytest.fixture
def app(tmp_path, monkeypatch, sign_in):
    monkeypatch.setattr(appserver, "CHATS", tmp_path / "chats")
    monkeypatch.setattr(appserver, "IMAGES", tmp_path / "images")
    monkeypatch.setattr(appserver, "SESSIONS", tmp_path / "sessions.json")
    sign_in("home-token")
    seen = []

    class FakeBrain:
        session_id = "s"
        lock = asyncio.Lock()

        async def reply(self, text):
            seen.append(text)
            return "I understand: X.\n[[CONFIRM]]" if text.rstrip().endswith("do you understand?") else "ok"

    monkeypatch.setattr(appserver, "_brain", lambda chat: FakeBrain())
    client = TestClient(appserver.app)
    chat = client.post("/api/chats", json={"project": "General"}, headers=AUTH).json()["id"]
    return client, seen, chat


def test_understanding_reply_gets_buttons_and_marker_is_hidden(app):
    client, seen, chat = app
    url = f"/api/chats/{chat}/messages"
    r = client.post(url, json={"text": "build x, do you understand?"}, headers=AUTH).json()
    assert r["confirm"] is True and "[[CONFIRM]]" not in r["text"] and r["text"] == "I understand: X."
    assert "[[CONFIRM]]" in seen[0]                     # Jarvis is told how to ask


def test_ordinary_message_has_no_buttons(app):
    client, seen, chat = app
    r = client.post(f"/api/chats/{chat}/messages", json={"text": "hello"}, headers=AUTH).json()
    assert "confirm" not in r


@pytest.mark.parametrize("choice,word", [("approve", "Start the work"), ("decline", "Start nothing")])
def test_tap_reaches_jarvis_and_chat_shows_choice_once(app, choice, word):
    client, seen, chat = app
    url = f"/api/chats/{chat}/messages"
    ask = client.post(url, json={"text": "do you understand?"}, headers=AUTH).json()
    client.post(url, json={"text": "", "decision": choice, "reply_to": ask["ts"]}, headers=AUTH)
    assert word in seen[-1]
    msgs = client.get(url, headers=AUTH).json()
    assert msgs[1]["decision"] == choice
    assert msgs[2]["text"] == choice.capitalize() and msgs[2]["decision"] == choice and msgs[2]["reply"]["ts"] == ask["ts"]
    n = len(seen)                                       # a second tap does nothing special
    client.post(url, json={"text": "", "decision": "decline", "reply_to": ask["ts"]}, headers=AUTH)
    assert "Start nothing" not in seen[-1] or choice == "decline"
    assert client.get(url, headers=AUTH).json()[1]["decision"] == choice
