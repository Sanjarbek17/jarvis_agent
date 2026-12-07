"""Tests for showing active model and account on the Jarvis website (/api/workers and web/app.js)."""
import json
import shutil
import subprocess
import time

from starlette.testclient import TestClient

from core import accounts, appserver, config, runner, usagewatch
from core.board import Ticket


def test_format_model_name():
    assert config.format_model_name("gemini-4-hydrogen-high") == "Gemini 4 Hydrogen (High)"
    assert config.format_model_name("gemini-4-neon-xhigh") == "Gemini 4 Neon (XHigh)"
    assert config.format_model_name("claude-opus-5-5") == "Claude Opus 5.5"
    assert config.format_model_name("claude-opus-5-5-high") == "Claude Opus 5.5 (High)"
    assert config.format_model_name("claude-sonnet-5-5") == "Claude Sonnet 5.5"
    assert config.format_model_name("gemini-pro-orchestrator-neon") == "Orchestrator (Neon)"
    assert config.format_model_name("custom-local-model") == "custom-local-model"
    assert config.format_model_name("") == ""


def test_claude_account_info_and_save_token(tmp_path, monkeypatch):
    cfg = tmp_path / ".claude.json"
    tok = tmp_path / "claude_token.json"
    monkeypatch.setattr(accounts, "CLAUDE_CONFIG_FILE", cfg)
    monkeypatch.setattr(accounts, "CLAUDE_TOKEN_FILE", tok)
    monkeypatch.delenv("CLAUDE_ACCOUNT_EMAIL", raising=False)
    monkeypatch.delenv("CLAUDE_ACCOUNT_ORG", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)

    cfg.write_text(json.dumps({
        "oauthAccount": {"emailAddress": "Javokhir@Humanola.com", "organizationName": "Humanola"}
    }))

    monkeypatch.setattr(accounts, "IS_MAC", True)
    assert accounts.claude_account_info() == {"email": "javokhir@humanola.com", "org": "Humanola"}

    # Saving token on Mac captures non-secret email & org for cluster nodes
    accounts.save_claude_token("sk-ant-oat01-test-token")
    saved = json.loads(tok.read_text())
    assert saved["email"] == "javokhir@humanola.com"
    assert saved["org"] == "Humanola"

    # Off Mac, claude_token.json metadata is used even if ~/.claude.json is absent
    cfg.unlink()
    monkeypatch.setattr(accounts, "IS_MAC", False)
    assert accounts.claude_account_info() == {"email": "javokhir@humanola.com", "org": "Humanola"}


def test_current_status_includes_model_and_account_for_both_engines(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "ACCOUNTS_FILE", tmp_path / "agy_accounts.json")
    monkeypatch.setattr(accounts, "APPLIED_FILE", tmp_path / "agy_applied.json")
    monkeypatch.setattr(accounts, "CLAUDE_CONFIG_FILE", tmp_path / ".claude.json")
    monkeypatch.setattr(accounts, "CLAUDE_TOKEN_FILE", tmp_path / "claude_token.json")
    monkeypatch.delenv("CLAUDE_ACCOUNT_EMAIL", raising=False)
    monkeypatch.setattr(usagewatch, "FILE", tmp_path / "usage_watch.json")
    monkeypatch.setattr(usagewatch, "fetch_gemini_quota", lambda: None)
    monkeypatch.setattr(
        usagewatch,
        "claude_usage",
        lambda wait=False: {
            "five_hour": {"util": 0.25, "resets_at": time.time() + 3600},
            "seven_day": {"util": 0.10, "resets_at": time.time() + 86400},
            "seen_at": time.time(),
        },
    )

    valid_payload = {"token": "tok", "id_token_email": "sanjarsaidov173@gmail.com"}
    accounts.save_store({
        "active_email": "sanjarsaidov173@gmail.com",
        "preferred_engine": "",
        "fallback_engine": "",
        "accounts": {
            "sanjarsaidov173@gmail.com": {
                "email": "sanjarsaidov173@gmail.com",
                "limited_until": 0.0,
                "payload": valid_payload,
            },
            "backup@gmail.com": {
                "email": "backup@gmail.com",
                "limited_until": 0.0,
                "payload": {"token": "tok2", "id_token_email": "backup@gmail.com"},
            },
        },
    })
    (tmp_path / ".claude.json").write_text(json.dumps({
        "oauthAccount": {"emailAddress": "javokhir@humanola.com", "organizationName": "Humanola"}
    }))
    monkeypatch.setattr(accounts, "IS_MAC", True)

    usagewatch.observe_gemini({
        "gemini_5h": {"utilization": 0.4, "remaining": 0.6, "resets_at": time.time() + 3600, "status": "allowed"},
        "gemini_weekly": {"utilization": 0.1, "remaining": 0.9, "resets_at": time.time() + 86400},
    })

    monkeypatch.setattr(usagewatch, "JARVIS_ENGINE", "antigravity")
    stat = usagewatch.current_status()
    assert stat["engine"] == "antigravity"
    assert stat["active_model"] == config.AGY_BRAIN_MODEL
    assert stat["active_model_label"] == config.format_model_name(config.AGY_BRAIN_MODEL)
    assert stat["active_account"] == "sanjarsaidov173@gmail.com"
    assert stat["antigravity_account"] == "sanjarsaidov173@gmail.com"
    assert stat["claude_account"] == "javokhir@humanola.com"
    assert stat["gemini"]["model_label"] == config.format_model_name(config.AGY_WORKER_MODEL)
    assert stat["gemini"]["account"] == "sanjarsaidov173@gmail.com"
    assert stat["claude"]["model_label"] == config.format_model_name(config.CLAUDE_BRAIN_MODEL)
    assert stat["claude"]["account"] == "javokhir@humanola.com"
    assert stat["claude"]["org"] == "Humanola"

    # Switch to Claude manual mode: active_model & active_account switch to Claude's
    st = accounts.load_store()
    st["preferred_engine"] = "claude"
    accounts.save_store(st)
    stat_c = usagewatch.current_status()
    assert stat_c["engine"] == "claude"
    assert stat_c["active_model"] == config.CLAUDE_BRAIN_MODEL
    assert stat_c["active_model_label"] == "Claude Opus 5.5"
    assert stat_c["active_account"] == "javokhir@humanola.com"
    assert stat_c["antigravity_account"] == "sanjarsaidov173@gmail.com"

    # Even if Claude email is unknown, active_account must not show the Antigravity email when on Claude
    (tmp_path / ".claude.json").unlink()
    stat_c_no_email = usagewatch.current_status()
    assert stat_c_no_email["engine"] == "claude"
    assert "active_account" not in stat_c_no_email
    assert stat_c_no_email["antigravity_account"] == "sanjarsaidov173@gmail.com"


def test_runner_snapshot_and_api_workers_include_model_and_account(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "LOGS", tmp_path)
    monkeypatch.setattr(accounts, "ACCOUNTS_FILE", tmp_path / "agy_accounts.json")
    monkeypatch.setattr(accounts, "APPLIED_FILE", tmp_path / "agy_applied.json")
    monkeypatch.setattr(accounts, "CLAUDE_CONFIG_FILE", tmp_path / ".claude.json")
    monkeypatch.setattr(accounts, "CLAUDE_TOKEN_FILE", tmp_path / "claude_token.json")
    monkeypatch.delenv("CLAUDE_ACCOUNT_EMAIL", raising=False)
    monkeypatch.setattr(usagewatch, "FILE", tmp_path / "usage_watch.json")
    monkeypatch.setattr(usagewatch, "fetch_gemini_quota", lambda: None)
    monkeypatch.setattr(usagewatch, "claude_usage", lambda wait=False: None)
    monkeypatch.setattr(accounts, "IS_MAC", True)

    accounts.save_store({
        "active_email": "sanjarsaidov173@gmail.com",
        "preferred_engine": "",
        "accounts": {
            "sanjarsaidov173@gmail.com": {
                "email": "sanjarsaidov173@gmail.com",
                "limited_until": 0.0,
                "payload": {"token": "tok", "id_token_email": "sanjarsaidov173@gmail.com"},
            }
        },
    })
    (tmp_path / ".claude.json").write_text(json.dumps({
        "oauthAccount": {"emailAddress": "javokhir@humanola.com", "organizationName": "Humanola"}
    }))

    r = runner.Runner(notify=None)
    r.current = {"99ecf9ad": Ticket(page_id="p1", ref="99ecf9ad", project="Jarvis", title="Show model",
                                     status="In progress", jarvis="Working", note="", sprint="", url="")}
    r.started = {"99ecf9ad": time.time() - 30}
    r._record_worker_info("99ecf9ad", "antigravity", "sanjarsaidov173@gmail.com")

    monkeypatch.setenv("APP_TOKEN", "t0k")
    monkeypatch.setattr(appserver, "worker_status", r.snapshot)
    client = TestClient(appserver.app)
    got = client.get("/api/workers", headers={"Authorization": "Bearer t0k"}).json()

    assert got["active_engine"] == "antigravity"
    assert got["active_model"] == config.AGY_BRAIN_MODEL
    assert got["active_model_label"] == config.format_model_name(config.AGY_BRAIN_MODEL)
    assert got["active_account"] == "sanjarsaidov173@gmail.com"
    assert got["claude_account"] == "javokhir@humanola.com"
    assert got["workers"][0]["model"] == config.AGY_WORKER_MODEL
    assert got["workers"][0]["model_label"] == config.format_model_name(config.AGY_WORKER_MODEL)
    assert got["workers"][0]["account"] == "sanjarsaidov173@gmail.com"


def test_web_app_js_syntax_and_rendering():
    node = shutil.which("node")
    assert node, "node is needed to check web/app.js"
    app_js = config.HERE / "web" / "app.js"
    res = subprocess.run([node, "--check", str(app_js)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    src = app_js.read_text()
    assert "activeStatusCard" in src
    assert "activeStatusSummary" in src
    assert "Using right now" in src
    assert "limit-active-pill" in src
