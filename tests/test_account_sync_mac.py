"""Ticket 88307078: an account switch on a server reaches the Mac too (over the Mac link) and the reply lists
every node, the one that switched included, plus the ones it didn't reach."""
import asyncio
import json

import httpx

from core import accounts, cluster, maclink, macjobs
from tests.test_engine_commands import _cred, _seed_store


def _server_with_peers(monkeypatch, emails):
    _seed_store(monkeypatch, emails)
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-tok")
    monkeypatch.setenv("JARVIS_PRIMARY", "namangan")
    monkeypatch.setattr(cluster, "IS_MAC", False)
    monkeypatch.setattr(cluster, "NODE_NAME", "namangan")
    monkeypatch.setattr(accounts, "NODE_NAME", "namangan")
    monkeypatch.setattr(cluster, "node_urls", lambda: {"andijon": "https://andijon.test", "namangan": "https://namangan.test"})
    st = accounts.load_store()
    st["active_email"], st["switched_at"] = emails[0], 1000.0
    accounts.save_store(st)


def _push(monkeypatch, mac_answer, online=True):
    calls = []

    async def fake_available(fresh=False):
        return online

    async def fake_call(op, timeout=60, **args):
        calls.append((op, args))
        return mac_answer

    monkeypatch.setattr(maclink, "available", fake_available)
    monkeypatch.setattr(maclink, "call", fake_call)

    async def run():
        transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))
        async with httpx.AsyncClient(transport=transport) as c:
            return await cluster.push_accounts_to_peers(client=c)

    return asyncio.run(run()), calls


def test_server_push_reaches_the_mac_over_the_link(monkeypatch):
    _server_with_peers(monkeypatch, ["a@gmail.com"])
    synced, calls = _push(monkeypatch, {"ok": True, "active_email": "a@gmail.com", "os_email": "a@gmail.com"})
    assert synced == ["andijon", "mac"]
    assert calls[0][0] == "accounts_sync"
    assert calls[0][1]["store"]["active_email"] == "a@gmail.com"


def test_mac_not_counted_when_its_keychain_stays_on_another_account(monkeypatch):
    _server_with_peers(monkeypatch, ["a@gmail.com"])
    synced, _ = _push(monkeypatch, {"ok": True, "active_email": "a@gmail.com", "os_email": "b@gmail.com"})
    assert synced == ["andijon"]


def test_mac_not_counted_when_the_link_is_down(monkeypatch):
    _server_with_peers(monkeypatch, ["a@gmail.com"])
    synced, calls = _push(monkeypatch, {"ok": True}, online=False)
    assert synced == ["andijon"] and calls == []


def test_mac_push_never_from_the_mac_itself(monkeypatch):
    _server_with_peers(monkeypatch, ["a@gmail.com"])
    monkeypatch.setattr(cluster, "IS_MAC", True)
    monkeypatch.setattr(cluster, "NODE_NAME", "mac")
    synced, calls = _push(monkeypatch, {"ok": True})
    assert calls == [] and sorted(synced) == ["andijon", "namangan"]


def test_switch_lists_every_node_and_the_missed_ones(monkeypatch):
    _server_with_peers(monkeypatch, ["a@gmail.com", "b@gmail.com"])

    async def no_probe(*a, **k):
        return None

    monkeypatch.setattr(accounts, "probe_current_quota", no_probe)
    synced, _ = _push(monkeypatch, {"ok": True, "os_email": "b@gmail.com"})   # warm-up: maclink fakes in place
    real = httpx.AsyncClient
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))
    monkeypatch.setattr(cluster.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))
    res = asyncio.run(accounts.switch_to_account("b@gmail.com"))
    assert res.switched and res.synced_nodes == ["namangan", "andijon", "mac"]
    note = accounts.sync_note(["namangan", "andijon"])
    assert "Synced to: namangan, andijon." in note and "Not reached yet: mac" in note
    assert "Not reached" not in accounts.sync_note(["namangan", "andijon", "mac"])


def test_mac_job_merges_the_store_and_switches_the_keychain(monkeypatch):
    _seed_store(monkeypatch, ["a@gmail.com"])
    st = accounts.load_store()
    st["active_email"], st["switched_at"] = "a@gmail.com", 1000.0
    accounts.save_store(st)
    accounts.save_applied("a@gmail.com", 1000.0)
    incoming = json.loads(json.dumps(st))
    incoming["accounts"]["b@gmail.com"] = {**st["accounts"]["a@gmail.com"], "email": "b@gmail.com",
                                           "payload": _cred("b@gmail.com")}
    incoming["active_email"], incoming["switched_at"], incoming["switched_by"] = "b@gmail.com", 2000.0, "namangan"

    job = macjobs.handlers(None, None)["accounts_sync"]
    res = asyncio.run(job({"store": incoming}))
    assert res == {"active_email": "b@gmail.com", "os_email": "b@gmail.com"}
    assert accounts.read_os_credential()["id_token_email"] == "b@gmail.com"
