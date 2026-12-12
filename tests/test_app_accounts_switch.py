"""Ticket 984496e8: the website switches account / engine like the chat commands."""
import pytest
from starlette.testclient import TestClient

from core import appserver, accounts, chatcmd

AUTH = {"Authorization": "Bearer home-token"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("APP_TOKEN", "home-token")
    sent = []

    async def fake_execute(text):
        sent.append(text)
        return "✅ done"

    monkeypatch.setattr(chatcmd, "execute", fake_execute)
    monkeypatch.setattr(accounts, "resolve_account",
                        lambda spec, store=None: ("b@x.com", "") if spec in ("2", "b@x.com") else ("", "unknown"))
    return TestClient(appserver.app), sent


def test_needs_login(client):
    c, _ = client
    assert c.post("/api/accounts/switch", json={"engine": "claude"}).status_code in (401, 403)


def test_switch_account_and_engine(client):
    c, sent = client
    assert c.post("/api/accounts/switch", json={"account": "2"}, headers=AUTH).json() == {"reply": "✅ done", "ok": True}
    c.post("/api/accounts/switch", json={"engine": "claude"}, headers=AUTH)
    c.post("/api/accounts/switch", json={"engine": "auto"}, headers=AUTH)
    assert sent == ["/account b@x.com", "/claude", "/engine auto"]


def test_bad_requests(client):
    c, sent = client
    assert c.post("/api/accounts/switch", json={"account": "nope"}, headers=AUTH).status_code == 400
    assert c.post("/api/accounts/switch", json={"engine": "x"}, headers=AUTH).status_code == 400
    assert sent == []
