"""Ticket 0f7d5ebb: the Gemini weekly limit was half ignored.

16:33 "falling back to Claude until 21:04" (the 5-hour reset, though the weekly bucket was used up),
16:36 "The Gemini 5-hour limit has reset" (the weekly bucket had trickled back to 0.29%, and only
exactly 0 counted as used up), the card showed "71% remaining" while nothing could run.
"""
import asyncio
import time

from core import accounts, usagewatch
from tests.test_limit_cooldown import _setup


def _qw(rem5, r5, remw, rw):
    return {
        "gemini_5h": {"remaining": rem5, "utilization": round(1 - rem5, 4), "resets_at": r5,
                      "status": "rejected" if rem5 <= 0 else "allowed"},
        "gemini_weekly": {"remaining": remw, "utilization": round(1 - remw, 4), "resets_at": rw},
    }


def test_weekly_trickle_is_not_a_reset(monkeypatch):
    monkeypatch.setattr(accounts, "is_claude_fallback", lambda *a: False)
    now = time.time()
    r5, rw = now + 4.5 * 3600, now + 43 * 3600
    hit = usagewatch.observe_gemini(_qw(0.71, r5, 0.0, rw))
    assert len(hit) == 1 and "weekly limit is used up" in hit[0]
    # 3 minutes later the weekly bucket reads 0.29%: still used up, no "has reset"
    assert usagewatch.observe_gemini(_qw(0.71, r5, 0.0029, rw)) == []
    assert usagewatch.check_reset() == []
    gem = usagewatch._load()["gemini"]
    assert gem["allowed"] is False and gem["limited_by"] == "weekly"
    # the app card is told it can't be used although the 5-hour bucket has 71%
    monkeypatch.setattr(usagewatch, "refresh_gemini_quota", lambda force=False: None)
    monkeypatch.setattr(usagewatch, "claude_usage", lambda wait=False: None)
    assert usagewatch.current_status()["gemini"]["limited_by"] == "weekly"
    # at the weekly reset the note names the weekly limit
    assert usagewatch.check_reset(now=rw + 1) == ["✅ The Gemini weekly limit has reset. Workers are running again."]


def test_weekly_real_refill_ends_it(monkeypatch):
    monkeypatch.setattr(accounts, "is_claude_fallback", lambda *a: False)
    now = time.time()
    r5, rw = now + 3600, now + 40 * 3600
    usagewatch.observe_gemini(_qw(0.71, r5, 0.0, rw))
    usagewatch.observe_gemini(_qw(0.71, r5, 0.8, rw))
    assert usagewatch._load()["gemini"]["allowed"] is True
    assert usagewatch.check_reset() == ["✅ The Gemini weekly limit has reset. Workers are running again."]


def test_fallback_lasts_until_the_weekly_reset(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path, ["a@gmail.com"])
    now = time.time()
    r5, rw = now + 4.5 * 3600, now + 43 * 3600
    reading = {"q": _qw(0.71, r5, 0.0, rw)}

    async def probe(timeout=20.0):
        return reading["q"]

    monkeypatch.setattr(accounts, "probe_current_quota", probe)
    # the worker reports the 5-hour window's reset time
    res = asyncio.run(accounts.handle_usage_limit("a@gmail.com", resets_at=r5, reason="worker_quota"))
    assert res.fallback_activated and res.earliest_reset == rw
    acct = accounts.load_store()["accounts"]["a@gmail.com"]
    assert acct["limited_until"] == rw and acct["limit_reason"] == "weekly"

    # the weekly trickle doesn't end the fallback
    reading["q"] = _qw(0.71, r5, 0.0029, rw)
    st = accounts.load_store()
    st["accounts"]["a@gmail.com"]["limited_until"] = time.time() - 1   # even with its cooldown gone
    accounts.save_store(st)
    assert asyncio.run(accounts.check_available_after_limit(probe_early=True)) is None
    assert accounts.is_claude_fallback()
    assert accounts.load_store()["accounts"]["a@gmail.com"]["limited_until"] == rw


def test_fresh_account_with_little_weekly_left_is_usable():
    now = time.time()
    q = _qw(0.9, now + 3600, 0.02, now + 40 * 3600)
    assert accounts._quota_exhausted(q, now=now) == (False, 0.0, "")
    assert accounts._quota_exhausted(q, now=now, after_weekly_hit=True)[0] is True
    assert accounts._hit_this_week({"limit_set_at": now - 600}, q, now)
    assert not accounts._hit_this_week({"limit_set_at": now - 8 * 86400}, q, now)
