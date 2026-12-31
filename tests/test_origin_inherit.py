"""Ticket 43c86f30: a job a worker files from an app chat's ticket still reaches Sanjar in that chat, told to him."""
import sys
from pathlib import Path
from types import SimpleNamespace

from core import origin


def test_child_ticket_inherits_the_chat():
    origin.set("427bcde0", {"channel": "app", "chat": "c1"})
    assert origin.inherit("ab5d28db", "427BCDE0 ")
    assert origin.get("ab5d28db")["chat"] == "c1"          # jarvis.asked_by_him(ab5d28db) is now true -> must tell him


def test_no_parent_origin_or_own_origin_kept():
    assert not origin.inherit("aaaa1111", "nope")
    origin.set("p1", {"channel": "app", "chat": "c1"})
    origin.set("k1", {"channel": "app", "chat": "c2"})
    assert not origin.inherit("k1", "p1")
    assert origin.get("k1")["chat"] == "c2"


def test_board_add_from_a_worker_inherits(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.parent / "scripts"))
    import board as cli
    origin.set("427bcde0", {"channel": "app", "chat": "c1"})
    monkeypatch.setenv("JARVIS_OWNER", "427bcde0")
    monkeypatch.setattr(cli.relay, "target_retrying", lambda: "")
    monkeypatch.setattr(cli.relay, "configured", lambda: False)
    monkeypatch.setattr(cli.localboard, "is_local", lambda p: True)
    monkeypatch.setattr(cli.localboard, "add_ticket", lambda *a, **k: SimpleNamespace(ref="beef0001"))
    monkeypatch.setattr(sys, "argv", ["board.py", "add", "X", "job"])
    assert cli.main() == 0
    assert origin.get("beef0001")["chat"] == "c1"
