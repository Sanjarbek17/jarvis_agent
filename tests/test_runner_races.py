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
