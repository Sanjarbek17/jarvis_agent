"""Ticket 32b91210: the app shows Claude's own live 5-hour and weekly usage, next to Gemini's."""
import time

from core import usagewatch

RAW = {"five_hour": {"utilization": 8.0, "resets_at": "2026-12-04T12:10:00.439124+00:00"},
       "seven_day": {"utilization": 35.0, "resets_at": "2026-12-05T21:00:00+00:00"},
       "seven_day_opus": None}


def test_parse_usage_answer():
    out = usagewatch.parse_claude_usage(RAW)
    assert out["five_hour"]["util"] == 0.08
    assert out["seven_day"]["util"] == 0.35
    assert out["five_hour"]["resets_at"] == 1796386200.439124
    assert usagewatch.parse_claude_usage({"five_hour": None}) is None
    assert usagewatch.parse_claude_usage("nope") is None


def test_current_status_uses_live_claude_with_weekly(monkeypatch):
    now = time.time()
    monkeypatch.setattr(usagewatch, "fetch_claude_usage", lambda: {
        "five_hour": {"util": 0.42, "resets_at": now + 3600}, "seven_day": {"util": 0.35, "resets_at": now + 86400 * 2}})
    # Gemini is the engine and owns the shared top-level window: Claude still shows its own numbers.
    usagewatch.observe_gemini({"gemini_5h": {"utilization": 0.5, "remaining": 0.5, "resets_at": now + 1800}})
    stat = usagewatch.current_status(force=True)
    c = stat["claude"]
    assert c["live"] is True
    assert c["util"] == 0.42 and round(c["remaining"], 2) == 0.58
    assert round(c["weekly_remaining"], 2) == 0.65 and c["weekly_resets_str"]
    assert "gemini" in stat


def test_live_reading_is_cached_and_refreshed_in_background(monkeypatch):
    calls = []
    now = time.time()

    def fake():
        calls.append(1)
        return {"five_hour": {"util": 0.1, "resets_at": now + 3600}}

    monkeypatch.setattr(usagewatch, "fetch_claude_usage", fake)
    assert usagewatch.claude_usage(wait=True)["five_hour"]["util"] == 0.1
    assert usagewatch.claude_usage()["five_hour"]["util"] == 0.1      # within the TTL: no new call
    assert len(calls) == 1


def test_window_past_its_reset_shows_unused(monkeypatch):
    now = time.time()
    monkeypatch.setattr(usagewatch, "fetch_claude_usage", lambda: {"five_hour": {"util": 0.9, "resets_at": now - 5}})
    stat = usagewatch.current_status(force=True)
    assert stat["claude"]["util"] == 0.0 and stat["claude"]["resets_at_str"] == ""


def test_no_login_falls_back_to_stream_readings():
    now = time.time()
    usagewatch.observe({"status": "allowed", "rateLimitType": "five_hour", "resetsAt": now + 7200, "utilization": 0.35})
    stat = usagewatch.current_status(force=True)
    assert stat["claude"]["util"] == 0.35 and "live" not in stat["claude"]


def test_gemini_reading_never_replaces_claudes(tmp_path, monkeypatch):
    monkeypatch.setattr(usagewatch, "FILE", tmp_path / "usage.json")
    now = time.time()
    usagewatch.observe({"unifiedWindows": {"five_hour": {"utilization": 0.42, "resetsAt": now + 3600}}})
    usagewatch.observe_gemini({"gemini_5h": {"utilization": 0.0, "remaining": 1.0, "resets_at": now + 18000}})
    usagewatch.reset_for_account_switch("a@b.c")
    s = usagewatch._load()
    assert s["engine"] == "claude" and s["util"] == 0.42 and s["window"] == int(now + 3600)
