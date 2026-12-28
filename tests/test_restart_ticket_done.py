"""A restart ticket is Done only after its restart happened (ticket 68ca829b)."""
import asyncio
import os

from core import restartwait
from scripts import restart_namangan


def test_state_follows_script(tmp_path):
    f = tmp_path / "r.json"
    restartwait.register(f, "abc", "namangan")
    assert restartwait.state(f, "abc") == "waiting"
    restartwait.finish(f, "abc", True)
    assert restartwait.state(f, "abc") == "done"
    restartwait.finish(f, "abc", False, "x")
    assert restartwait.state(f, "abc") == "failed"


def test_dead_script_counts_as_failed(tmp_path):
    f = tmp_path / "r.json"
    restartwait.register(f, "abc", "namangan", pid=2**22 + 12345)
    assert restartwait.state(f, "abc") == "failed"
    assert "stopped" in restartwait.detail(f, "abc")


def test_no_ticket_restarts_are_not_recorded(tmp_path):
    f = tmp_path / "r.json"
    restartwait.register(f, "forwarded", "satira")
    restartwait.register(f, "", "satira")
    assert restartwait.refs(f) == []


def test_script_reports_outcome(tmp_path, monkeypatch):
    f = tmp_path / "r.json"
    monkeypatch.setattr(restart_namangan, "TICKETS", f)
    seen = []
    monkeypatch.setattr(restart_namangan, "_run", lambda argv=None, **k: seen.append(restartwait.state(f, "t1")) or 0)
    assert restart_namangan.main(["t1", "0"]) == 0
    assert seen == ["waiting"] and restartwait.state(f, "t1") == "done"
    monkeypatch.setattr(restart_namangan, "_run", lambda argv=None, **k: 1)
    restart_namangan.main(["t2", "0"])
    assert restartwait.state(f, "t2") == "failed"
    def boom(argv=None, **k): raise RuntimeError("x")
    monkeypatch.setattr(restart_namangan, "_run", boom)
    try:
        restart_namangan.main(["t3", "0"])
    except RuntimeError:
        pass
    assert restartwait.state(f, "t3") == "failed"


def _settle(tmp_path, monkeypatch, st, detail="why"):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from core import runner
    f = tmp_path / "r.json"
    monkeypatch.setattr(runner, "RESTART_TICKETS", f)
    restartwait.register(f, "t1", "namangan")
    if st != "waiting":
        restartwait.finish(f, "t1", st == "done", detail)
    t = SimpleNamespace(ref="t1", jarvis="Waiting", page_id="p", project="P")
    monkeypatch.setattr(runner.board, "find", AsyncMock(return_value=t))
    r = runner.Runner(AsyncMock())
    r._write = AsyncMock()
    r.notify = AsyncMock()
    asyncio.run(r._settle_restarts())
    return r, f


def test_runner_settles_done_after_restart(tmp_path, monkeypatch):
    r, f = _settle(tmp_path, monkeypatch, "done", detail="")
    assert r._write.call_args.kwargs["jarvis"] == "Done" and restartwait.refs(f) == []
    assert "new code" in r.notify.call_args.args[2]


def test_runner_settles_done_with_old_code_warning(tmp_path, monkeypatch):
    r, f = _settle(tmp_path, monkeypatch, "done", detail="satira stayed on old code (dirty_skipped, head=7cded68)")
    kw = r._write.call_args.kwargs
    assert kw["jarvis"] == "Done"
    assert "satira stayed on old code" in kw["note"]
    assert "satira stayed on old code" in kw["log_lines"][0]
    assert "satira stayed on old code" in r.notify.call_args.args[2]


def test_runner_fails_when_restart_failed(tmp_path, monkeypatch):
    r, f = _settle(tmp_path, monkeypatch, "failed")
    assert r._write.call_args.kwargs["jarvis"] == "Failed"


def test_runner_keeps_waiting(tmp_path, monkeypatch):
    r, f = _settle(tmp_path, monkeypatch, "waiting")
    r._write.assert_not_called() and restartwait.refs(f) == ["t1"]
