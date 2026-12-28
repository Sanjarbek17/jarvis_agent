"""A node that can't SSH to the one running Jarvis asks its node agent for the safe restart (ticket bbe9f11e)."""
from types import SimpleNamespace

import httpx
from starlette.testclient import TestClient

from core import cluster
from scripts import ask_safe_restart, node_agent


def test_endpoint_needs_the_token_and_runs_the_waiting_restart(monkeypatch):
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "tok")
    calls = []
    monkeypatch.setattr(node_agent.subprocess, "run", lambda argv, **k: calls.append((argv, k["env"])) or SimpleNamespace(
        returncode=0, stdout="safe restart scheduled:", stderr=""))
    client = TestClient(node_agent.build_app())         # no lifespan: the supervisor stays off
    assert client.post("/cluster/safe_restart").status_code == 401 and not calls
    r = client.post("/cluster/safe_restart", headers={"Authorization": "Bearer tok"})
    assert r.status_code == 200 and r.json()["ok"] and "scheduled" in r.json()["output"]
    (argv, env), = calls
    assert argv[1].endswith("safe_restart_namangan.sh") and argv[2:] == ["forwarded", "0"]
    # never forwarded on, and late enough for the answer to get out before the restart kills the agent
    assert env["JARVIS_NO_FORWARD"] == "1" and float(env["JARVIS_RESTART_DELAY"]) > 5

    calls.clear()
    r2 = client.post("/cluster/safe_restart", headers={"Authorization": "Bearer tok"}, json={"ticket": "t66278e59"})
    assert r2.status_code == 200 and calls[0][1]["JARVIS_RESTART_TICKET"] == "t66278e59"


def _answer(monkeypatch, status, body):
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "tok")
    monkeypatch.setattr(cluster, "node_urls", lambda: {"satira": "https://n"})
    seen = []
    monkeypatch.setattr(ask_safe_restart.httpx, "post", lambda url, headers, timeout, **kw: seen.append((url, headers, kw.get("json")))
                        or httpx.Response(status, json=body))
    return seen


def test_script_reports_the_real_outcome(monkeypatch, capsys):
    seen = _answer(monkeypatch, 200, {"ok": True, "output": "safe restart scheduled:"})
    assert ask_safe_restart.main(["satira"]) == 0 and "scheduled" in capsys.readouterr().out
    assert seen == [("https://n/cluster/safe_restart", {"Authorization": "Bearer tok"}, None)]
    assert ask_safe_restart.main(["satira", "t66278e59"]) == 0
    assert seen[-1] == ("https://n/cluster/safe_restart", {"Authorization": "Bearer tok"}, {"ticket": "t66278e59"})
    _answer(monkeypatch, 500, {"ok": False, "output": "ERROR: x"})
    assert ask_safe_restart.main(["satira"]) == 1
    _answer(monkeypatch, 404, {})                       # a node agent with older code
    assert ask_safe_restart.main(["satira"]) == 1 and "404" in capsys.readouterr().err
    assert ask_safe_restart.main(["nowhere"]) == 1
