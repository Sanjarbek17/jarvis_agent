import asyncio
from core import runner


def test_forget_remote_worker_tells_its_node(monkeypatch):
    calls = []
    monkeypatch.setattr(runner, "_set_worker", lambda ref, e: calls.append(("set", ref, e)))
    monkeypatch.setattr(runner, "_remote_hosts", lambda: ("satira",))

    async def fake_cleanup(host, ref, remove_worktrees=True):
        calls.append(("cleanup", host, ref))
        return {}

    monkeypatch.setattr(runner.remote, "cleanup_remote_worker", fake_cleanup)
    asyncio.run(runner._forget_worker("abc", {"host": "satira"}))
    assert ("cleanup", "satira", "abc") in calls and ("set", "abc", None) in calls
    calls.clear()
    asyncio.run(runner._forget_worker("abc", {"host": runner.NODE_NAME}))
    assert calls == [("set", "abc", None)]
