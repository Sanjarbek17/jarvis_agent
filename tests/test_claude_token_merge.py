import json

from core import accounts


def _setup(monkeypatch, tmp_path, local):
    f = tmp_path / "claude_token.json"
    if local is not None:
        f.write_text(json.dumps(local))
    monkeypatch.setattr(accounts, "CLAUDE_TOKEN_FILE", f)
    monkeypatch.setattr(accounts, "IS_MAC", True)   # no env side effects
    return f


def test_newer_token_replaces_older(monkeypatch, tmp_path):
    f = _setup(monkeypatch, tmp_path, {"token": "sk-ant-old", "saved_at": 10})
    assert accounts.merge_claude_token({"token": "sk-ant-new", "saved_at": 20, "email": "a@b.c"})
    assert json.loads(f.read_text())["token"] == "sk-ant-new"
    assert oct(f.stat().st_mode & 0o777) == "0o600"


def test_older_token_never_overwrites_newer(monkeypatch, tmp_path):
    f = _setup(monkeypatch, tmp_path, {"token": "sk-ant-new", "saved_at": 20})
    assert not accounts.merge_claude_token({"token": "sk-ant-old", "saved_at": 10})
    assert json.loads(f.read_text())["token"] == "sk-ant-new"


def test_bad_or_missing_payload_ignored(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, None)
    assert not accounts.merge_claude_token(None)
    assert not accounts.merge_claude_token({"token": "nope", "saved_at": 5})
    assert accounts.merge_claude_token({"token": "sk-ant-x", "saved_at": 5})


def test_export_carries_token(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, {"token": "sk-ant-x", "saved_at": 1})
    assert accounts._with_claude_token({"accounts": {}})["claude_token"]["token"] == "sk-ant-x"
