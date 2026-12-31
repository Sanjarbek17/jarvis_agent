"""A slow or hung board must not start a ticket twice or freeze the runner."""
import asyncio
from types import SimpleNamespace as NS

import pytest

from core import ghboard, runner


def test_a_ticket_already_starting_is_not_picked_again():
    ticket = NS(ref="r1", project="Jarvis", due="")
    me = NS(count=lambda project: 0, running={"r1": object()}, retry_at={}, finished={}, last_start={})
    assert runner.Runner.pick(me, [ticket]) == []


def test_a_hung_gh_is_killed_and_reported(monkeypatch, tmp_path):
    hung = tmp_path / "gh"
    hung.write_text("#!/bin/sh\nexec sleep 30\n")
    hung.chmod(0o755)
    monkeypatch.setattr(ghboard, "GH", str(hung))
    monkeypatch.setattr(ghboard, "GH_TIMEOUT", 0.2)
    with pytest.raises(RuntimeError, match="no answer"):
        asyncio.run(ghboard._gh("project", "item-list", "4"))


def test_a_stopped_ticket_queued_again_is_not_held_by_the_just_finished_guard(monkeypatch):
    """Pause takes the ticket off the queue; once that is written its 'finished' mark is dropped (ticket 49e69825)."""
    monkeypatch.setattr(runner.board, "startable", lambda t: True)
    monkeypatch.setattr(runner, "project_stopped", lambda p: "")
    monkeypatch.setattr(runner, "project_cap", lambda p: 1)
    ticket = NS(ref="r1", project="Jarvis", due="")
    me = NS(count=lambda project: 0, running={}, retry_at={}, finished={"r1": 10**9}, last_start={})
    assert runner.Runner.pick(me, [ticket]) == []          # just finished: held
    me.finished.pop("r1")                                  # what _work now does after unqueue
    assert runner.Runner.pick(me, [ticket]) == [ticket]
