"""The Code Reviewer's review history keeps full reports and recovers older ones (ticket 14a4ca39)."""
from types import SimpleNamespace

from core import autoreview, reviewlog


def test_record_and_history(tmp_path, monkeypatch):
    monkeypatch.setattr(reviewlog, "DIR", tmp_path / "reviews")
    monkeypatch.setattr(autoreview, "FILE", tmp_path / "ar.json")
    autoreview._save({"tickets": {"r1": {"kind": "review", "of": "a"}, "f1": {"kind": "fix", "of": "r1"}}})
    report = "Long report\n" * 300 + "VERDICT: PROBLEMS\n- a.py: fix x\n- b.py: fix y"
    card = SimpleNamespace(ref="r1", project="P", title="Review: Do a thing")
    reviewlog.record(card, report)
    reviewlog.record(SimpleNamespace(ref="f1", project="P", title="Fix"), "x")     # fixes are not reviews
    rows = reviewlog.history()
    assert [r["ref"] for r in rows] == ["r1"]
    assert rows[0]["title"] == "Do a thing" and rows[0]["result"] == "problems" and rows[0]["findings"] == 2
    assert "report" not in rows[0] and reviewlog.one("r1")["report"] == report and reviewlog.one("f1") is None


def test_clean_and_check_title():
    d = reviewlog._summary("c", "P", "Check the fix: Fix review findings: Review: Thing", "check", "x", 1.0, "ok\nVERDICT: CLEAN", False)
    assert d["title"] == "Thing" and d["result"] == "clean" and d["findings"] == 0
