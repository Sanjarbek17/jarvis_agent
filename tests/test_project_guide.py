"""Ticket 203660ef: a project's AGENTS.md and own skills can be read from its chats."""
import pytest
from starlette.testclient import TestClient

from core import appserver, projectguide

AUTH = {"Authorization": "Bearer home-token"}


@pytest.fixture
def client(tmp_path, monkeypatch, sign_in):
    monkeypatch.setattr(appserver, "SESSIONS", tmp_path / "sessions.json")
    sign_in("home-token")
    (tmp_path / "a/.claude/skills/deploy").mkdir(parents=True)
    (tmp_path / "a/AGENTS.md").write_text("# A\nknow this")
    (tmp_path / "a/.claude/skills/deploy/SKILL.md").write_text("---\nname: deploy\ndescription: Ship it\n---\nbody")
    (tmp_path / "b").mkdir()
    monkeypatch.setattr(projectguide, "DEV", tmp_path)
    projects = {"A": {"folders": ["a"]}, "B": {"folders": ["b"]}, "C": {"folders": ["gone"]}}
    for mod in (projectguide, appserver):
        monkeypatch.setattr(mod, "PROJECTS", projects)
        monkeypatch.setattr(mod, "reload_projects", lambda: True)
    monkeypatch.setattr(projectguide, "NODE_NAME", "satira")
    monkeypatch.setattr(projectguide, "remote_hosts", lambda: ("andijon", "namangan"))
    monkeypatch.setattr("core.config.project_host", lambda p: "namangan")
    asked.clear()

    async def fake_call(host, method, path, payload=None, timeout=20.0):
        asked.append((host, path))
        if host == "andijon":
            return {"ok": False, "error": "offline"}
        if path == "/projects/guide/skill":
            return {"ok": True, "text": "remote skill key=sk-" + "a" * 30}
        return {"ok": True, "found": True, "agents": {"path": "x/AGENTS.md", "text": "# remote\npw sk-" + "b" * 30},
                "skills": [{"name": "deploy", "description": "Ship"}], "note": ""}

    monkeypatch.setattr("core.remote.call_node", fake_call)
    return TestClient(appserver.app)


asked: list = []


def test_project_with_agents_and_skills(client):
    g = client.get("/api/projects/A/guide", headers=AUTH).json()
    assert g["agents"]["text"].startswith("# A") and g["skills"] == [{"name": "deploy", "description": "Ship it"}]
    assert "body" in client.get("/api/projects/A/guide?skill=deploy", headers=AUTH).json()["text"]


def test_project_without_either_says_so(client):
    g = client.get("/api/projects/B/guide", headers=AUTH).json()
    assert g["agents"] is None and g["skills"] == [] and "no AGENTS.md" in g["note"]


def test_folder_missing_here_is_fetched_from_the_node_that_has_it_and_scrubbed(client):
    g = client.get("/api/projects/C/guide", headers=AUTH).json()
    assert asked[0][0] == "namangan" and g["agents"]["text"].startswith("# remote")
    assert "sk-b" not in g["agents"]["text"] and g["skills"][0]["name"] == "deploy"
    t = client.get("/api/projects/C/guide?skill=deploy", headers=AUTH).json()["text"]
    assert "sk-a" not in t and t.startswith("remote skill")


def test_no_node_answers_says_so(client, monkeypatch):
    async def down(*a, **k):
        raise OSError("down")
    monkeypatch.setattr("core.remote.call_node", down)
    assert "didn't answer" in client.get("/api/projects/C/guide", headers=AUTH).json()["note"]
    assert client.get("/api/projects/C/guide?skill=deploy", headers=AUTH).status_code == 404


def test_node_agent_answers_from_its_own_folders(client):
    from scripts import node_agent
    r = node_agent.project_guide_rpc({"project": "A"})
    assert r["ok"] and r["found"] and r["agents"]["text"].startswith("# A")
    assert node_agent.project_guide_rpc({"project": "C"})["found"] is False
    assert "body" in node_agent.project_guide_rpc({"project": "A", "skill": "deploy"}, skill=True)["text"]


def test_unknown_project_and_skill(client):
    assert client.get("/api/projects/Z/guide", headers=AUTH).status_code == 404
    assert client.get("/api/projects/A/guide?skill=nope", headers=AUTH).status_code == 404
    assert client.get("/api/projects/A/guide").status_code in (401, 403)
