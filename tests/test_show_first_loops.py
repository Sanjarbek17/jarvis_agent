"""Ticket 6015f66a: loops started on a relay or pinned host pass "Sanjar asked for it" on to the board CLI, which holds the rest."""
import sys

import pytest

from core import bcloop, localboard, scenarioloop, showfirst, storyloop
from scripts import board as board_cli


def _capture(monkeypatch, mod):
    calls = []
    monkeypatch.setattr(mod, "_run_board_cli", lambda argv, stdin="": calls.append(argv) or "abc12345")
    monkeypatch.setattr(storyloop.relay, "target", lambda: "http://relay")
    return calls


@pytest.mark.parametrize("by_sanjar", [False, True])
def test_remote_paths_pass_by_sanjar(monkeypatch, by_sanjar):
    calls = _capture(monkeypatch, storyloop)
    storyloop._add_board_ticket("P", "t", "b", by_sanjar=by_sanjar)
    scenarioloop._add_board_ticket("P", "t", "b", host="", by_sanjar=by_sanjar)
    bcloop._add_ticket({"project": "P"}, "t", "b", by_sanjar=by_sanjar)                     # relay
    monkeypatch.setattr(storyloop.relay, "target", lambda: "")
    bcloop._add_ticket({"project": "P", "host": "andijon"}, "t", "b", by_sanjar=by_sanjar)   # pinned host
    assert len(calls) == 4
    assert all(("--by-sanjar" in c) == by_sanjar for c in calls)


def test_cli_holds_unless_by_sanjar(monkeypatch, tmp_path):
    monkeypatch.setattr(showfirst, "HELD", tmp_path / "held.json")
    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    monkeypatch.setattr(localboard, "_ready", set())
    monkeypatch.setattr(localboard, "is_local", lambda p: True)
    monkeypatch.setattr(localboard.employees, "pick", lambda *a, **k: "builder")
    monkeypatch.setattr(board_cli.relay, "target_retrying", lambda *a, **k: "")
    showfirst.hold("aaaa1111", "P")
    refs = {}
    for name, extra in (("auto", []), ("his", ["--by-sanjar"])):
        monkeypatch.setattr(sys, "argv", ["board.py", "add", "P", name, "--text", "x", "--queue", *extra])
        board_cli.main()
        refs[name] = next(t for t in localboard.tickets("P") if t.title == name)
    assert refs["auto"].jarvis != "Queued" and showfirst.is_parked(refs["auto"].ref)
    assert refs["his"].jarvis == "Queued"
