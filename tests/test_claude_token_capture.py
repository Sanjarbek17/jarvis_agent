import asyncio

from core import accounts


def test_find_token():
    t = "sk-ant-oat01-" + "a" * 40
    assert accounts.find_claude_token(f"here it is {t} thanks") == t
    assert accounts.find_claude_token("no token here") == ""


def test_capture_saves_and_confirms(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "CLAUDE_TOKEN_FILE", tmp_path / "claude_token.json")
    t = "sk-ant-oat01-" + "b" * 40

    async def ok(token, timeout=90.0):
        return True, "a test call worked"

    async def sw(target=""):
        return accounts.EngineSwitchResult(switched=True)

    async def sync():
        return []

    monkeypatch.setattr(accounts, "verify_claude_token", ok)
    monkeypatch.setattr(accounts, "switch_engine", sw)
    monkeypatch.setattr(accounts, "_sync_to_cluster", sync)
    out = asyncio.run(accounts.capture_claude_token(f"my token {t}"))
    assert t not in out and "saved" in out
    st = accounts.claude_token_status()
    assert st["saved"] and st["last4"] == t[-4:]


def test_bad_token_not_saved(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "CLAUDE_TOKEN_FILE", tmp_path / "claude_token.json")

    async def bad(token, timeout=90.0):
        return False, "401"

    monkeypatch.setattr(accounts, "verify_claude_token", bad)
    out = asyncio.run(accounts.capture_claude_token("sk-ant-" + "c" * 30))
    assert "did not save" in out and not accounts.claude_token_status()["saved"]
