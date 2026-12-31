"""Ticket d8b6b99b: a report pushed while the brain is answering is checked against that answer before it is saved."""
import asyncio
import time

import pytest
from starlette.testclient import TestClient

from core import appserver

AUTH = {"Authorization": "Bearer home-token"}


def _setup(tmp_path, monkeypatch, sign_in, push_during_first):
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
            if len(seen) == 1 and push_during_first:
                c = appserver.load_chat(self.chat)
                c["messages"].append({"role": "jarvis", "text": "REPORT: ticket X failed", "ts": time.time(), "pushed": True})
                appserver.save_chat(c)
            return f"answer {len(seen)}"

    brain = FakeBrain()
    monkeypatch.setattr(appserver, "_brain", lambda chat: brain)
    client = TestClient(appserver.app)
    chat = client.post("/api/chats", json={"project": "General"}, headers=AUTH).json()["id"]
    brain.chat = chat
    return client, seen, chat


def test_push_during_reply_is_rechecked_and_only_final_saved(tmp_path, monkeypatch, sign_in):
    client, seen, chat = _setup(tmp_path, monkeypatch, sign_in, True)
    url = f"/api/chats/{chat}/messages"
    r = client.post(url, json={"text": "how is ticket X?"}, headers=AUTH).json()
    assert len(seen) == 2 and "REPORT: ticket X failed" in seen[1] and "REPORT" not in seen[0]
    assert r["text"] == "answer 2"
    texts = [m["text"] for m in client.get(url, headers=AUTH).json()]
    assert "answer 1" not in texts and "answer 2" in texts
    assert appserver._unseen_pushes(appserver.load_chat(chat)) == ""     # marked as seen
    client.post(url, json={"text": "and now?"}, headers=AUTH)
    assert len(seen) == 3 and "REPORT" not in seen[2]


def test_no_second_ask_without_push(tmp_path, monkeypatch, sign_in):
    client, seen, chat = _setup(tmp_path, monkeypatch, sign_in, False)
    client.post(f"/api/chats/{chat}/messages", json={"text": "hi"}, headers=AUTH)
    assert len(seen) == 1
    assert "Status is Done but whose Jarvis column is Queued or Working" in seen[0]


def test_failed_recheck_keeps_first_answer(tmp_path, monkeypatch, sign_in):
    """Ticket bd15632c: a second ask that raises must not replace the good first answer with an error."""
    client, seen, chat = _setup(tmp_path, monkeypatch, sign_in, True)
    brain = appserver._brain(None)
    first = brain.reply

    async def reply(text):
        if seen:                     # second ask
            raise RuntimeError("boom")
        return await first(text)
    brain.reply = reply
    r = client.post(f"/api/chats/{chat}/messages", json={"text": "how is ticket X?"}, headers=AUTH).json()
    assert r["text"] == "answer 1"


def test_failed_recheck_leaves_the_push_unseen_for_the_next_ask(tmp_path, monkeypatch, sign_in):
    """Ticket b59f1a09: the brain never saw the report, so the next message must still include it."""
    client, seen, chat = _setup(tmp_path, monkeypatch, sign_in, True)
    brain = appserver._brain(None)
    first = brain.reply
    fail = [True]

    async def reply(text):
        if len(seen) == 1 and fail[0]:
            seen.append(text)
            raise RuntimeError("boom")
        return await first(text)
    brain.reply = reply
    url = f"/api/chats/{chat}/messages"
    client.post(url, json={"text": "how is ticket X?"}, headers=AUTH)
    c = appserver.load_chat(chat)
    push_ts = [m["ts"] for m in c["messages"] if m.get("pushed")][0]
    assert c["seen_pushes"] < push_ts
    fail[0] = False
    client.post(url, json={"text": "and now?"}, headers=AUTH)
    assert "REPORT: ticket X failed" in seen[-1]
    assert appserver.load_chat(chat)["seen_pushes"] >= push_ts
