"""Ticket 1dbdf53e: the engine/account kept switching every ~30 minutes.

A limit hit from chat / auto-answer / memory came without a reset time, so the account was only
marked limited for DEFAULT_COOLDOWN (30 min) although its real reset was hours away. When the 30 min
ran out it looked free, Jarvis switched back to it, the next request was refused, fallback again...
"""
import asyncio
import time
from unittest.mock import AsyncMock

from core import accounts, cluster
from tests.test_account_autoswitch import _seed_store
from tests.test_limit_flapping import _q


def _setup(monkeypatch, tmp_path, emails):
    _seed_store(monkeypatch, tmp_path, emails)
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=[]))
    monkeypatch.setattr(accounts, "JARVIS_ENGINE", "antigravity")
    monkeypatch.setattr(accounts, "claude_fallback_enabled", lambda: True)


def test_hit_without_reset_time_waits_for_the_real_reset(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, ["a@gmail.com"])
    r5 = time.time() + 3 * 3600
    reading = {"q": _q(0.0076, r5)}       # the trickle right after the hit

    async def probe(timeout=20.0):
        return reading["q"]

    monkeypatch.setattr(accounts, "probe_current_quota", probe)
    res = asyncio.run(accounts.handle_usage_limit("a@gmail.com", reason="autoanswer_quota"))
    assert res.fallback_activated
    acct = accounts.load_store()["accounts"]["a@gmail.com"]
    assert acct["limited_until"] == r5    # not now + 30 min
    assert accounts.load_store()["fallback_until"] == r5

    # 40 minutes later (past the old 30-min cooldown) nothing switches back
    monkeypatch.setattr(accounts.time, "time", lambda: r5 - 3 * 3600 + 40 * 60)
    assert asyncio.run(accounts.check_available_after_limit()) is None
    assert accounts.is_claude_fallback()


def test_hit_without_reset_time_uses_last_reading_when_probe_fails(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, ["a@gmail.com", "b@gmail.com"])
    r5 = time.time() + 2 * 3600
    st = accounts.load_store()
    st["accounts"]["b@gmail.com"].update(quota_5h_remaining=0.0, quota_5h_resets_at=r5)
    accounts.save_store(st)
    monkeypatch.setattr(accounts, "probe_current_quota", AsyncMock(return_value=None))
    st = accounts.load_store()
    st["active_email"] = "b@gmail.com"
    accounts.save_store(st)
    until, _ = asyncio.run(accounts._real_reset(accounts.load_store(), "b@gmail.com", "a@gmail.com", time.time()))
    assert until == r5


def test_unknown_reset_still_falls_back_to_cooldown(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, ["a@gmail.com"])
    monkeypatch.setattr(accounts, "probe_current_quota", AsyncMock(return_value=None))
    now = time.time()
    asyncio.run(accounts.handle_usage_limit("a@gmail.com", reason="brain_quota"))
    until = accounts.load_store()["accounts"]["a@gmail.com"]["limited_until"]
    assert now + accounts.DEFAULT_COOLDOWN - 5 < until < now + accounts.DEFAULT_COOLDOWN + 30
