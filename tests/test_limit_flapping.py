"""Ticket afbdc95d: no flapping limit / account-switch notes.

After a 5-hour hit, Antigravity's bucket refills a trickle (0% -> ~1%) long before its reset time.
That trickle used to count as "reset": Jarvis ended the Claude fallback, the next request hit the
limit again, and Sanjar got "used up" / "has reset" / "switching back" notes every few minutes.
"""
import asyncio
import time
from unittest.mock import AsyncMock

from core import accounts, cluster, usagewatch
from tests.test_account_autoswitch import _seed_store


def _q(remaining, resets_at):
    return {"gemini_5h": {"remaining": remaining, "utilization": round(1 - remaining, 4), "resets_at": resets_at,
                          "status": "rejected" if remaining <= 0 else "allowed"}}


def test_trickle_after_hit_is_not_a_gemini_reset(monkeypatch):
    monkeypatch.setattr(accounts, "is_claude_fallback", lambda *a: False)
    r = time.time() + 4 * 3600
    hit = usagewatch.observe_gemini(_q(0.0, r))
    assert len(hit) == 1 and "used up" in hit[0]
    # 10 minutes later the bucket reads 1%: still used up, no "has reset", no "99%" warning
    assert usagewatch.observe_gemini(_q(0.01, r)) == []
    assert usagewatch.check_reset() == []
    assert usagewatch._load()["gemini"]["allowed"] is False
    assert not usagewatch.allowed_since(time.time() - 60)
    # used up again: no second "used up" note in the same window
    assert usagewatch.observe_gemini(_q(0.0, r)) == []
    # a real early reset (bucket back up) still ends it at once
    assert usagewatch.observe_gemini(_q(0.9, r)) == []
    done = usagewatch.check_reset()
    assert done == ["✅ The Gemini 5-hour limit has reset. Workers are running again."]


def test_claude_reading_never_announces_geminis_reset(monkeypatch):
    """Claude and Gemini shared one reset_due: an allowed Claude reading during the fallback made
    "The Claude 5-hour limit has reset" go out for Gemini's pending reset."""
    monkeypatch.setattr(accounts, "is_claude_fallback", lambda *a: False)
    r = time.time() + 4 * 3600
    usagewatch.observe_gemini(_q(0.0, r))
    monkeypatch.setattr(accounts, "is_claude_fallback", lambda *a: True)
    claude = {"unifiedWindows": {"five_hour": {"utilization": 0.3, "resetsAt": time.time() + 3600, "status": "allowed"}}}
    assert usagewatch.observe(claude) == []
    assert usagewatch.check_reset() == []
    assert usagewatch.check_reset(now=r + 1) == ["✅ The Gemini 5-hour limit has reset. Workers are running again."]


def test_fallback_not_ended_by_trickle_after_hit(tmp_path, monkeypatch):
    _seed_store(monkeypatch, tmp_path, ["a@gmail.com", "b@gmail.com"])
    monkeypatch.setattr(cluster, "push_accounts_to_peers", AsyncMock(return_value=[]))
    monkeypatch.setattr(accounts, "JARVIS_ENGINE", "antigravity")
    monkeypatch.setattr(accounts, "claude_fallback_enabled", lambda: True)
    now = time.time()
    r5 = now + 4 * 3600
    reading = {"q": _q(0.0, r5)}

    async def probe(timeout=20.0):
        return reading["q"]

    monkeypatch.setattr(accounts, "probe_current_quota", probe)
    res = asyncio.run(accounts.handle_usage_limit("a@gmail.com", resets_at=r5, reason="worker_quota"))
    assert res.fallback_activated and accounts.is_claude_fallback()

    # the trickle: both accounts read 1% before their reset time -> stay in the fallback
    reading["q"] = _q(0.01, r5)
    assert asyncio.run(accounts.check_available_after_limit(probe_early=True)) is None
    assert accounts.is_claude_fallback()

    # a cooldown that expired early (no reset time was known) doesn't end it either
    st = accounts.load_store()
    st["accounts"]["b@gmail.com"]["limited_until"] = time.time() - 1
    accounts.save_store(st)
    assert asyncio.run(accounts.check_available_after_limit(probe_early=True)) is None
    assert accounts.is_claude_fallback()
    assert accounts.load_store()["accounts"]["b@gmail.com"]["limited_until"] == r5

    # a real reset (bucket back up) ends it
    reading["q"] = _q(0.95, r5)
    st = accounts.load_store()
    st["accounts"]["a@gmail.com"]["limited_until"] = time.time() - 1
    accounts.save_store(st)
    sw = asyncio.run(accounts.check_available_after_limit(probe_early=True))
    assert sw and sw.switched and sw.returned_from_fallback
    assert not accounts.is_claude_fallback()


def test_fresh_account_with_little_left_is_still_usable():
    """Only an account already refused in this window needs the bucket back up; others use what's left."""
    now = time.time()
    assert accounts._quota_exhausted(_q(0.03, now + 3600), now=now) == (False, 0.0, "")
    assert accounts._quota_exhausted(_q(0.03, now + 3600), now=now, after_hit=True)[0] is True
    assert accounts._hit_this_window({"limit_set_at": now - 600}, _q(0.03, now + 3600), now)
    assert not accounts._hit_this_window({"limit_set_at": now - 6 * 3600}, _q(0.03, now + 3600), now)
    assert not accounts._hit_this_window({"limit_set_at": 0.0}, _q(0.03, now + 3600), now)
