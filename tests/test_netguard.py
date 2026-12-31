"""Ticket 75d52384: a test that reaches for a real outside address fails, even when the code swallows the error."""
import asyncio
import contextlib
import socket
import subprocess

import httpx
import pytest

from core import board
from tests import netguard


@pytest.fixture
def reached():
    """What the guard noted in this test, taken away again so that this test itself passes."""
    netguard.reached.clear()
    yield netguard.reached
    netguard.reached.clear()


def test_lookups_and_connections_outside_are_blocked_and_noted(reached):
    for host in ("api.notion.com", b"node-namangan.sanjarbek17.uz"):
        with pytest.raises(socket.gaierror):
            socket.getaddrinfo(host, 443)
    with pytest.raises(socket.gaierror):
        socket.gethostbyname("api.telegram.org")
    with socket.socket() as s, pytest.raises(OSError):
        s.connect(("192.0.2.1", 443))
    with socket.socket(type=socket.SOCK_DGRAM) as s, pytest.raises(OSError):
        s.sendto(b"x", ("192.0.2.1", 53))
    assert [r.split(" ")[0] for r in reached] == [
        "api.notion.com:443", "node-namangan.sanjarbek17.uz:443", "api.telegram.org", "192.0.2.1:443", "192.0.2.1:53"]
    assert "tests/test_netguard.py" in reached[0]


def test_a_swallowed_async_request_is_noted_too(reached):
    async def go():
        async with httpx.AsyncClient() as c:
            with contextlib.suppress(httpx.HTTPError):
                await c.get("https://api.notion.com/v1/users")
    asyncio.run(go())
    assert reached == ["api.notion.com:443"]


def test_the_real_jarvis_is_never_started_or_stopped(reached):
    """The failover loop of three tests started a second real Jarvis when the real nodes didn't answer."""
    from scripts import node_agent
    assert node_agent._start_local_jarvis() is False
    with pytest.raises(OSError):
        subprocess.Popen(["systemctl", "--user", "--no-block", "restart", "jarvis-node.service"])
    assert [r.split(" (from")[0] for r in reached][0] == "systemctl --user start jarvis.service"
    assert "jarvis-node.service" in reached[-1]
    for unit in ("jarvis.service", "jarvis-proxy.service"):
        for verb in (["restart"], ["reload"], ["reload-or-restart"], ["enable", "--now"], ["disable", "--now"]):
            assert netguard._touches_jarvis(["systemctl", "--user", *verb, unit]), (verb, unit)
    reached.clear()
    for harmless in (["systemctl", "--user", "is-active", "jarvis.service"],
                     ["systemctl", "--user", "stop", "jarvis-wrapper-test-1.service"], "echo start jarvis"):
        assert not netguard._touches_jarvis(harmless)


def test_a_second_install_changes_nothing():
    before = subprocess.Popen.__init__, socket.getaddrinfo, socket.socket.connect
    netguard.install()
    assert (subprocess.Popen.__init__, socket.getaddrinfo, socket.socket.connect) == before


def test_this_machine_stays_reachable(reached):
    with socket.create_server(("127.0.0.1", 0)) as srv:
        with socket.create_connection(("localhost", srv.getsockname()[1]), timeout=5):
            pass
    assert reached == []


def test_the_fixture_fails_a_test_that_reached_out(reached):
    reached.append("api.notion.com:443")
    with pytest.raises(pytest.fail.Exception, match="api.notion.com"):
        netguard.fail_if_reached()
    assert reached == []                      # the next test starts clean
    netguard.fail_if_reached()


def test_notion_and_github_cards_read_as_empty(reached):
    assert asyncio.run(board.body_lines("2f1c0000-0000-0000-0000-000000000000")) == []
    assert reached == []
