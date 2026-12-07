"""Ticket 0965df43: Track and show Gemini limit status on app."""
import json
import time

import pytest

from core import runner, usagewatch


SAMPLE_QUOTA_RAW = {
    "response": {
        "groups": [
            {
                "displayName": "Gemini Models",
                "buckets": [
                    {
                        "bucketId": "gemini-weekly",
                        "remainingFraction": 0.85,
                        "resetTime": "2026-11-27T06:38:58Z",
                    },
                    {
                        "bucketId": "gemini-5h",
                        "remainingFraction": 0.52,
                        "resetTime": "2026-11-20T11:38:58Z",
                    },
                ],
            }
        ]
    }
}


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(usagewatch, "FILE", tmp_path / "usage.json")
    monkeypatch.setattr(usagewatch, "DAEMON_DIRS", [tmp_path / "daemon"])
    monkeypatch.setattr(usagewatch, "_last_gemini_fail", 0.0)


def test_parse_gemini_quota_summary():
    parsed = usagewatch.parse_gemini_quota_summary(SAMPLE_QUOTA_RAW)
    assert parsed is not None
    assert "gemini_5h" in parsed
    assert "gemini_weekly" in parsed

    g5h = parsed["gemini_5h"]
    assert g5h["remaining"] == 0.52
    assert g5h["utilization"] == 0.48
    assert g5h["status"] == "allowed"
    assert g5h["resets_at"] > 0

    gwk = parsed["gemini_weekly"]
    assert gwk["remaining"] == 0.85
    assert gwk["utilization"] == 0.15


def test_observe_gemini_close_warning_sent_once():
    reset = time.time() + 3600
    info_low = {
        "gemini_5h": {
            "utilization": 0.50,
            "remaining": 0.50,
            "resets_at": reset,
            "status": "allowed",
        }
    }
    assert usagewatch.observe_gemini(info_low) == []

    info_high = {
        "gemini_5h": {
            "utilization": 0.84,
            "remaining": 0.16,
            "resets_at": reset,
            "status": "allowed",
        }
    }
    notes = usagewatch.observe_gemini(info_high)
    assert len(notes) == 1
    assert "Gemini's 5-hour usage is at 84%" in notes[0]
    assert "resets at" in notes[0]

    # Same window: not repeated
    assert usagewatch.observe_gemini(info_high) == []

    # Next window: can trigger again
    info_next = {
        "gemini_5h": {
            "utilization": 0.85,
            "remaining": 0.15,
            "resets_at": reset + 18000,
            "status": "allowed",
        }
    }
    assert len(usagewatch.observe_gemini(info_next)) == 1


def test_observe_gemini_used_up_and_reset():
    reset = time.time() + 600
    info_exhausted = {
        "gemini_5h": {
            "utilization": 1.0,
            "remaining": 0.0,
            "resets_at": reset,
            "status": "rejected",
        }
    }
    hit = usagewatch.observe_gemini(info_exhausted)
    assert len(hit) == 1
    assert "Gemini 5-hour limit is used up" in hit[0]
    assert time.strftime("%H:%M", time.localtime(reset)) in hit[0]

    # No duplicate while used up
    assert usagewatch.observe_gemini(info_exhausted) == []
    assert usagewatch.recently_hit()

    # Before reset time: no reset note
    assert usagewatch.check_reset(now=reset - 10) == []

    # After reset time: reset note sent once
    reset_notes = usagewatch.check_reset(now=reset + 10)
    assert len(reset_notes) == 1
    assert "Gemini 5-hour limit has reset" in reset_notes[0]
    assert usagewatch.check_reset(now=reset + 60) == []


def test_observe_handles_raw_gemini_payload():
    reset = time.time() + 1800
    raw = {
        "response": {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {
                            "bucketId": "gemini-5h",
                            "remainingFraction": 0.15,
                            "resetTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(reset)),
                        }
                    ],
                }
            ]
        }
    }
    notes = usagewatch.observe(raw)
    assert len(notes) == 1
    assert "Gemini" in notes[0]
    assert "85%" in notes[0]


def test_status_line_and_current_status():
    reset = time.time() + 3600
    usagewatch.observe_gemini({
        "gemini_5h": {
            "utilization": 0.48,
            "remaining": 0.52,
            "resets_at": reset,
            "status": "allowed",
        },
        "gemini_weekly": {
            "utilization": 0.15,
            "remaining": 0.85,
            "resets_at": reset + 86400 * 6,
        },
    })
    line = usagewatch.status_line("gemini")
    assert "Gemini 5-hour usage: 48%" in line
    assert "resets at" in line

    curr = usagewatch.current_status()
    assert "gemini" in curr
    assert curr["gemini"]["remaining"] == 0.52
    assert curr["gemini"]["util"] == 0.48
    assert "resets_at_str" in curr["gemini"]
    assert curr["gemini"]["weekly_remaining"] == 0.85

    summary = usagewatch.limit_summary()
    assert "Gemini 5h: 52% remaining" in summary


def test_runner_detects_gemini_quota_exhaustion():
    assert runner.hit_limit("Error: individual quota reached for gemini-4-hydrogen-high", True, 0) > time.time()
    assert runner.hit_limit("Exception: MODEL_CAPACITY_EXHAUSTED", True, 0) > time.time()
    assert runner.hit_limit("ResourceExhausted: 429 quota exhausted", True, 0) > time.time()


def test_runner_snapshot_includes_limits(monkeypatch):
    r = runner.Runner(lambda *a: None)
    snap = r.snapshot()
    assert "limits" in snap
    assert "limit_status" in snap


def test_gemini_quota_live_refresh_when_stale(monkeypatch):
    now = time.time()
    reset = now + 7200
    usagewatch.observe_gemini({
        "gemini_5h": {
            "utilization": 0.20,
            "remaining": 0.80,
            "resets_at": reset,
            "status": "allowed",
        }
    })
    # Make cached reading older than GEMINI_CACHE_TTL
    s = usagewatch._load()
    s["gemini"]["seen_at"] = now - (usagewatch.GEMINI_CACHE_TTL + 5)
    usagewatch._save(s)

    called = []

    def mock_fetch():
        called.append(True)
        return {
            "gemini_5h": {
                "utilization": 0.65,
                "remaining": 0.35,
                "resets_at": reset,
                "status": "allowed",
            }
        }

    monkeypatch.setattr(usagewatch, "fetch_gemini_quota", mock_fetch)

    curr = usagewatch.current_status()
    assert len(called) == 1
    assert curr["gemini"]["util"] == 0.65
    assert curr["gemini"]["remaining"] == 0.35

    line = usagewatch.status_line("gemini")
    assert "65%" in line


def test_gemini_quota_uses_cache_within_ttl(monkeypatch):
    now = time.time()
    reset = now + 7200
    usagewatch.observe_gemini({
        "gemini_5h": {
            "utilization": 0.20,
            "remaining": 0.80,
            "resets_at": reset,
            "status": "allowed",
        }
    })
    # Cache is fresh (seen_at is 5s ago)
    s = usagewatch._load()
    s["gemini"]["seen_at"] = now - 5
    usagewatch._save(s)

    called = []
    monkeypatch.setattr(usagewatch, "fetch_gemini_quota", lambda: called.append(True))

    curr = usagewatch.current_status()
    assert len(called) == 0
    assert curr["gemini"]["util"] == 0.20


def test_gemini_quota_refreshes_when_window_resets(monkeypatch):
    now = time.time()
    # Cache has expired window (past reset time)
    expired_reset = now - 60
    usagewatch.observe_gemini({
        "gemini_5h": {
            "utilization": 0.90,
            "remaining": 0.10,
            "resets_at": expired_reset,
            "status": "allowed",
        }
    })
    # Even if seen_at is recent, window is in the past
    s = usagewatch._load()
    s["gemini"]["seen_at"] = now - 2
    usagewatch._save(s)

    new_reset = now + 18000
    called = []

    def mock_fetch():
        called.append(True)
        return {
            "gemini_5h": {
                "utilization": 0.05,
                "remaining": 0.95,
                "resets_at": new_reset,
                "status": "allowed",
            }
        }

    monkeypatch.setattr(usagewatch, "fetch_gemini_quota", mock_fetch)

    curr = usagewatch.current_status()
    assert len(called) == 1
    assert curr["gemini"]["status"] != "Reset"
    assert curr["gemini"]["util"] == 0.05
    assert curr["gemini"]["remaining"] == 0.95

    line = usagewatch.status_line("gemini")
    assert "Gemini 5-hour usage: 5%" in line


def test_gemini_quota_force_refresh(monkeypatch):
    now = time.time()
    reset = now + 7200
    usagewatch.observe_gemini({
        "gemini_5h": {
            "utilization": 0.10,
            "remaining": 0.90,
            "resets_at": reset,
            "status": "allowed",
        }
    })
    called = []

    def mock_fetch():
        called.append(True)
        return {
            "gemini_5h": {
                "utilization": 0.30,
                "remaining": 0.70,
                "resets_at": reset,
                "status": "allowed",
            }
        }

    monkeypatch.setattr(usagewatch, "fetch_gemini_quota", mock_fetch)

    # Cache is fresh, but force=True triggers fetch
    curr = usagewatch.current_status(force=True)
    assert len(called) == 1
    assert curr["gemini"]["util"] == 0.30


def test_gemini_quota_graceful_fallback_when_daemon_fails(monkeypatch):
    now = time.time()
    reset = now + 3600
    usagewatch.observe_gemini({
        "gemini_5h": {
            "utilization": 0.40,
            "remaining": 0.60,
            "resets_at": reset,
            "status": "allowed",
        }
    })
    # Stale cache
    s = usagewatch._load()
    s["gemini"]["seen_at"] = now - 100
    usagewatch._save(s)

    monkeypatch.setattr(usagewatch, "fetch_gemini_quota", lambda: None)

    # Should not raise exception, falls back to cached data
    curr = usagewatch.current_status()
    assert curr["gemini"]["util"] == 0.40
    assert curr["gemini"]["remaining"] == 0.60


def test_fetch_gemini_quota_falls_back_to_agy_cli_without_daemon(monkeypatch, tmp_path):
    """Namangan/Andijon servers have no hub_*.json daemon; fetch_gemini_quota uses `agy usage --json`."""
    from types import SimpleNamespace

    agy_json = json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.83,
                                "reset_time": "2026-12-14T11:41:37Z",
                            },
                            {
                                "id": "gemini-5h",
                                "window": "5h",
                                "remaining_fraction": 0.38,
                                "reset_time": "2026-12-07T16:41:37Z",
                            },
                        ],
                    }
                ]
            },
        },
    })
    fake_cli = tmp_path / "agy"
    fake_cli.write_text("#!/bin/sh\n")
    monkeypatch.setattr(usagewatch, "AGY_CLI", str(fake_cli))
    monkeypatch.setattr(usagewatch, "fetch_gemini_quota_cli", usagewatch._fetch_gemini_quota_cli)

    seen_cmds = []

    def fake_run(cmd, **kw):
        seen_cmds.append(cmd)
        return SimpleNamespace(returncode=0, stdout=agy_json, stderr="")

    monkeypatch.setattr(usagewatch.subprocess, "run", fake_run)
    quota = usagewatch.fetch_gemini_quota()
    assert seen_cmds == [[str(fake_cli), "usage", "--json"]]
    assert quota is not None
    assert quota["gemini_5h"]["remaining"] == 0.38
    assert quota["gemini_weekly"]["remaining"] == 0.83

    curr = usagewatch.current_status()
    assert curr["gemini"]["remaining"] == 0.38
    assert curr["gemini"]["weekly_remaining"] == 0.83
    assert curr["gemini"]["weekly_resets_str"]


def test_fetch_gemini_quota_skips_hub_older_than_account_switch(monkeypatch, tmp_path):
    from core import accounts

    daemon = tmp_path / "daemon"
    daemon.mkdir()
    hub = daemon / "hub_123.json"
    hub.write_text(json.dumps({"httpsPort": 12345, "csrfToken": "tok"}))
    # Pretend an account switch happened after the hub daemon file was created
    accounts.save_applied("new@gmail.com", hub.stat().st_mtime + 60)

    monkeypatch.setattr(usagewatch, "fetch_gemini_quota_cli", lambda: {
        "gemini_5h": {"utilization": 0.1, "remaining": 0.9, "resets_at": time.time() + 3600, "status": "allowed"}
    })
    quota = usagewatch.fetch_gemini_quota()
    assert quota is not None and quota["gemini_5h"]["remaining"] == 0.9


def test_unstarted_5h_window_is_observed_cached_and_displayed(monkeypatch):
    now = time.time()
    monkeypatch.setattr(usagewatch, "fetch_gemini_quota", lambda: {
        "gemini_5h": {"utilization": 0.0, "remaining": 1.0, "resets_at": 0.0, "status": "allowed"},
        "gemini_weekly": {"utilization": 0.05, "remaining": 0.95, "resets_at": now + 86400 * 3},
    })
    curr = usagewatch.current_status()
    assert curr["gemini"]["remaining"] == 1.0
    assert curr["gemini"]["util"] == 0.0
    assert curr["gemini"]["resets_at_str"] == ""
    assert curr["gemini"]["status"] == "Not started"
    assert curr["gemini"]["weekly_remaining"] == 0.95
    assert curr["gemini"]["weekly_resets_str"]

    # Must not be immediately stale within GEMINI_CACHE_TTL
    s = usagewatch._load()
    assert usagewatch.gemini_is_stale(s["gemini"], now=s["gemini"]["seen_at"] + 5) is False


def test_account_switch_clears_quota_and_next_status_refreshes(monkeypatch):
    now = time.time()
    usagewatch.observe_gemini({
        "gemini_5h": {"utilization": 0.9, "remaining": 0.1, "resets_at": now + 3600, "status": "allowed"}
    })
    usagewatch.reset_for_account_switch("fresh@gmail.com", quota=None)
    s = usagewatch._load()
    assert usagewatch.gemini_is_stale(s["gemini"], now=now) is True

    monkeypatch.setattr(usagewatch, "fetch_gemini_quota", lambda: {
        "gemini_5h": {"utilization": 0.12, "remaining": 0.88, "resets_at": now + 18000, "status": "allowed"}
    })
    curr = usagewatch.current_status()
    assert curr["gemini"]["remaining"] == 0.88


def test_workers_endpoint_returns_gemini_limit_off_event_loop(monkeypatch):
    from starlette.testclient import TestClient
    from core import appserver

    now = time.time()
    monkeypatch.setattr(usagewatch, "fetch_gemini_quota", lambda: {
        "gemini_5h": {"utilization": 0.62, "remaining": 0.38, "resets_at": now + 3000, "status": "allowed"},
        "gemini_weekly": {"utilization": 0.17, "remaining": 0.83, "resets_at": now + 500000},
    })
    r = runner.Runner(notify=None)
    monkeypatch.setenv("APP_TOKEN", "t0k")
    monkeypatch.setattr(appserver, "worker_status", r.snapshot)
    client = TestClient(appserver.app)
    res = client.get("/api/workers", headers={"Authorization": "Bearer t0k"})
    assert res.status_code == 200
    body = res.json()
    assert body["limits"]["gemini"]["remaining"] == 0.38
    assert body["limits"]["gemini"]["weekly_remaining"] == 0.83
