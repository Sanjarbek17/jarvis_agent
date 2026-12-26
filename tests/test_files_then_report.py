"""Ticket 6a72603f: files and the finish report of one ticket are one announcement, never a repeated question."""
from core import outbox, reports


def _iso(tmp_path, monkeypatch):
    monkeypatch.setattr(reports, "FILES", tmp_path / "f.json")


def test_files_then_answer_means_report_is_held_back(tmp_path, monkeypatch):
    _iso(tmp_path, monkeypatch)
    reports.note_files("0772e32c", "chatA")
    at = reports.files_sent("0772e32c")["at"]
    assert reports.files_sent("0772e32c")
    assert not reports.files_answered("0772e32c", [{"role": "jarvis", "ts": at + 1}])   # unanswered: still goes (as a note)
    assert reports.files_answered("0772e32c", [{"role": "me", "text": "ok good", "ts": at + 5}])
    assert not reports.files_answered("0772e32c", [{"role": "me", "ts": at - 5}])        # older talk doesn't count


def test_ticket_without_files_is_untouched(tmp_path, monkeypatch):
    _iso(tmp_path, monkeypatch)
    assert reports.files_sent("zzz") == {}
    assert not reports.files_answered("zzz", [{"role": "me", "ts": 9e12}])


def test_first_delivery_time_wins(tmp_path, monkeypatch):
    _iso(tmp_path, monkeypatch)
    reports.note_files("a", "c1")
    first = reports.files_sent("a")["at"]
    reports.note_files("a", "c2")
    assert reports.files_sent("a") == {"at": first, "chat": "c1"}


def test_send_carries_ticket(tmp_path, monkeypatch):
    got = {}
    monkeypatch.setattr(outbox, "drop", lambda note: got.update(note) or "n")
    monkeypatch.setattr(outbox, "wait_done", lambda name, wait=0: {"ok": True})
    monkeypatch.setattr("core.relay.target_retrying", lambda *a, **k: "")
    f = tmp_path / "a.png"; f.write_bytes(b"x")
    outbox.send(file=f, ticket="0772e32c")
    assert got["ticket"] == "0772e32c"
