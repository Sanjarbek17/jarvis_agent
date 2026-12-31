"""A finished ticket is not re-queued while another open ticket already carries its follow-up (ticket 6e115263)."""
import asyncio
from types import SimpleNamespace as NS

from core import board, config, covered, localboard, origin, tools


def _server(monkeypatch, tmp_path):
    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    monkeypatch.setattr(localboard, "_ready", set())
    monkeypatch.setitem(config.PROJECTS, "Jarvis", {"folders": [], "local": True})
    monkeypatch.setattr(board, "boards", lambda: {"Jarvis": "local"})
    monkeypatch.setattr(origin, "FILE", tmp_path / "ticket_origin.json")
    tools.hooks.runner = NS(current={})
    return tools.make_server("Telegram")


def T(ref, title, status="", jarvis=""):
    return NS(ref=ref, title=title, status=status, jarvis=jarvis)


def test_covering_finds_open_ticket_naming_ref():
    ts = [T("5018f892", "Pin node name", jarvis="Done"),
          T("3245ed9a", "Finish merge of 5018f892 into dev", jarvis="Working"),
          T("aaaaaaaa", "Other", jarvis="Queued")]
    assert covered.covering("5018f892", ts, lambda t: "") == "3245ed9a"
    assert covered.covering("bbbbbbbb", ts, lambda t: "") == ""


def test_text_counts_and_finished_or_self_do_not():
    ts = [T("3245ed9a", "Merge", jarvis="Done"), T("c1", "x", jarvis="Queued")]
    ts[1].ref = "c1c1c1c1"
    assert covered.covering("5018f892", ts, lambda t: "see ticket 5018f892") == "c1c1c1c1"
    assert covered.covering("5018f892", [ts[0]], lambda t: "5018f892") == ""
    assert covered.covering("5018f89", ts, lambda t: "5018f892") == ""   # a ref is not a prefix match


def test_queue_ticket_refuses_when_follow_up_exists(monkeypatch, tmp_path):
    s = _server(monkeypatch, tmp_path)
    done = localboard.add_ticket("Jarvis", "Pin node name", "body", queued=False)
    localboard.update(localboard.get(done.ref if hasattr(done, "ref") else done), jarvis="Done")
    ref = done.ref if hasattr(done, "ref") else done
    localboard.add_ticket("Jarvis", "Finish merge", f"merge ticket-{ref} into dev", queued=True)
    out = str(asyncio.run(s.call_tool("queue_ticket", {"project": "Jarvis", "ticket": ref})))
    assert "NOT queued" in out and "already names it" in out
    assert localboard.get(ref).jarvis == "Done"
