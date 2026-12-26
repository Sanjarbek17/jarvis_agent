"""Hosted services are only "healthy" when the public link opens (ticket 04e925ad)."""
from scripts import host_service as hs


def test_missing_public_dns_is_not_live(monkeypatch):
    monkeypatch.setattr(hs, "_resolves", lambda r, d: False)
    res = hs.check_public("x.sanjarbek17.uz", "/health", 200)
    assert not res["live"] and "no public DNS record" in res["reason"]


def test_other_servers_answer_is_not_live(monkeypatch):
    monkeypatch.setattr(hs, "_resolves", lambda r, d: True)
    monkeypatch.setattr(hs, "_probe_url", lambda *a, **k: (True, 404, "/"))
    res = hs.check_public("x.sanjarbek17.uz", "/health", 200)
    assert not res["live"] and "another server" in res["reason"]


def test_live_when_dns_and_https_match(monkeypatch):
    monkeypatch.setattr(hs, "_resolves", lambda r, d: True)
    monkeypatch.setattr(hs, "_probe_url", lambda *a, **k: (True, 200, "/health"))
    assert hs.check_public("x.sanjarbek17.uz", "/health", 200)["live"]


def test_reserved_names_are_never_overwritten():
    assert not hs.ensure_dns("node-andijon.sanjarbek17.uz")["ok"]
