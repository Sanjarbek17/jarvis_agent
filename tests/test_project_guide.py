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
    return TestClient(appserver.app)


def test_project_with_agents_and_skills(client):
    g = client.get("/api/projects/A/guide", headers=AUTH).json()
    assert g["agents"]["text"].startswith("# A") and g["skills"] == [{"name": "deploy", "description": "Ship it"}]
    assert "body" in client.get("/api/projects/A/guide?skill=deploy", headers=AUTH).json()["text"]


def test_project_without_either_says_so(client):
    g = client.get("/api/projects/B/guide", headers=AUTH).json()
    assert g["agents"] is None and g["skills"] == [] and "no AGENTS.md" in g["note"]
    assert "another computer" in client.get("/api/projects/C/guide", headers=AUTH).json()["note"]


def test_unknown_project_and_skill(client):
    assert client.get("/api/projects/Z/guide", headers=AUTH).status_code == 404
    assert client.get("/api/projects/A/guide?skill=nope", headers=AUTH).status_code == 404
    assert client.get("/api/projects/A/guide").status_code in (401, 403)
