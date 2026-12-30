"""Tests for project-level and per-ticket deploy permissions (ticket f7a0883e)."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from core import autoanswer, config, grants, runner, tools
from core.board import Ticket


def _use_temp_projects(monkeypatch, tmp_path, projects_dict):
    pfile = tmp_path / "projects.json"
    pfile.write_text(json.dumps(projects_dict))
    monkeypatch.setattr(config, "PROJECTS_FILE", pfile)
    monkeypatch.setattr(config, "_projects", {"mtime": 0.0, "version": 0})
    saved = dict(config.PROJECTS)
    config.PROJECTS.clear()
    config.reload_projects()
    return saved


def _restore_projects(saved):
    config.PROJECTS.clear()
    config.PROJECTS.update(saved)
    config._projects["mtime"] = 0.0


def test_going_live_rule_dev_vs_real_users(tmp_path, monkeypatch):
    """Ticket 08da2487: in-development projects deploy once tested; Theater/School/Obod Mahalla need Sanjar per ticket."""
    monkeypatch.setattr(grants, "GRANTS", tmp_path / "grants.json")
    # no real_users flag in this node's projects.json: the code's own list still protects them
    saved = _use_temp_projects(monkeypatch, tmp_path, {n: {"about": n, "folders": []} for n in
                               ("Jarvis App", "Game", "Portfolio", "Theater", "School", "Obod Mahalla")})
    try:
        for n in ("Jarvis App", "Game", "Portfolio"):
            assert config.project_deploy_allowed(n) is True
        for n in ("Theater", "School", "Obod Mahalla"):
            assert config.project_deploy_allowed(n) is False
            t = Ticket(page_id="local:x", ref="rx1", project=n, title="Release", status="", jarvis="", note="", sprint="", url="")
            assert "deploy to production servers" in next(l for l in runner._worker_prompt(t, runner.SHOTS).splitlines() if l.startswith("Never:"))
            card = NS(project=n, ref="rx1")
            assert autoanswer.is_permission("May I deploy to production?", card) is True
        card = NS(project="Portfolio", ref="rx2")
        assert autoanswer.is_permission("May I deploy to production?", card) is False
        assert autoanswer.is_permission("Can I pay for the plan?", card) is True
        assert autoanswer.is_permission("Can I delete the data?", card) is True
        # a ticket grant still opens a real-users project
        grants.allow("rx1", grants.DEPLOY, "deploy it")
        assert autoanswer.is_permission("deploy?", NS(project="Theater", ref="rx1")) is False
    finally:
        _restore_projects(saved)


def test_never_do_variants():
    base = config.never_do()
    assert base == config.NEVER_DO
    assert "push to main/master" in base
    assert "deploy to production servers" in base

    main_only = config.never_do(push_main=True)
    assert main_only == config.NEVER_DO_MAIN_OK
    assert "push to main/master" not in main_only
    assert "deploy to production servers" in main_only

    theater_deploy = config.never_do(deploy=True, project="Portfolio")
    assert "deploy to production servers" not in theater_deploy.splitlines()[0]
    assert "push to main/master" in theater_deploy.splitlines()[0]
    assert "workers on Portfolio to deploy its releases to production servers" in theater_deploy

    ticket_deploy = config.never_do(deploy=True)
    assert "deploy to production servers" not in ticket_deploy.splitlines()[0]
    assert "THIS ticket to deploy to production servers" in ticket_deploy

    both = config.never_do(push_main=True, deploy=True, project="Portfolio")
    assert "push to main/master" not in both.splitlines()[0]
    assert "deploy to production servers" not in both.splitlines()[0]
    assert "push / merge to main" in both
    assert "workers on Portfolio to deploy its releases" in both


def test_project_deploy_allowed_and_projects_text(tmp_path, monkeypatch):
    saved = _use_temp_projects(monkeypatch, tmp_path, {
        "Portfolio": {"about": "site", "folders": ["backend/madaniyat_backend"], "host": "namangan"},
        "School": {"about": "school backend", "folders": ["backend/school_backend"], "host": "namangan"},
    })
    try:
        assert config.project_deploy_allowed("Portfolio") is True
        assert config.project_deploy_allowed("School") is False
        assert config.project_deploy_allowed("Unknown") is False

        lines = config.projects_text().splitlines()
        assert lines[0].startswith("- Portfolio [namangan]:") and lines[0].endswith(", no board, deploy allowed)")
        assert lines[1].startswith("- School [namangan]:") and lines[1].endswith(", no board, real users: deploy needs Sanjar)")
    finally:
        _restore_projects(saved)


def test_worker_prompt_respects_project_and_ticket_deploy_grants(tmp_path, monkeypatch):
    monkeypatch.setattr(grants, "GRANTS", tmp_path / "grants.json")
    saved = _use_temp_projects(monkeypatch, tmp_path, {
        "Portfolio": {"about": "site", "folders": []},
        "School": {"about": "school", "folders": []},
    })
    try:
        theater_t = Ticket(page_id="local:1", ref="th1", project="Portfolio", title="Release", status="", jarvis="", note="", sprint="", url="")
        theater_prompt = runner._worker_prompt(theater_t, runner.SHOTS)
        assert "deploy to production servers" not in next(l for l in theater_prompt.splitlines() if l.startswith("Never:"))
        assert "workers on Portfolio to deploy its releases to production servers" in theater_prompt

        school_t = Ticket(page_id="local:2", ref="sc1", project="School", title="Fix", status="", jarvis="", note="", sprint="", url="")
        school_prompt = runner._worker_prompt(school_t, runner.SHOTS)
        assert "deploy to production servers" in school_prompt

        grants.allow("sc1", grants.DEPLOY, "deploy this fix")
        school_granted = runner._worker_prompt(school_t, runner.SHOTS)
        assert "THIS ticket to deploy to production servers" in school_granted
        assert "deploy to production servers," not in school_granted

        grants.revoke("sc1")
        assert "deploy to production servers," in runner._worker_prompt(school_t, runner.SHOTS)
    finally:
        _restore_projects(saved)


def test_allow_and_revoke_deploy_tools(tmp_path, monkeypatch):
    monkeypatch.setattr(grants, "GRANTS", tmp_path / "grants.json")
    ticket = Ticket(page_id="local:abc", ref="ab12cd34", project="School", title="Deploy API", status="In progress",
                    jarvis="Needs me", note="", sprint="", url="")
    logged = []

    async def find_any(ref):
        return ticket if ref == ticket.ref else None

    async def append_log(page_id, lines):
        logged.append((page_id, lines))

    monkeypatch.setattr(tools.board, "find_any", find_any)
    monkeypatch.setattr(tools.board, "append_log", append_log)

    srv = tools.make_server("Telegram")
    res = asyncio.run(srv.call_tool("allow_deploy", {"ticket_ref": "ab12cd34", "sanjar_words": "yes deploy it"}))
    assert "ab12cd34 may deploy to production" in str(res)
    assert grants.allowed("ab12cd34", grants.DEPLOY) is True
    assert logged == [("local:abc", ["Sanjar allowed deploying to production for this ticket: yes deploy it"])]

    rev = asyncio.run(srv.call_tool("revoke_deploy", {"ticket_ref": "ab12cd34"}))
    assert "permission to deploy to production removed" in str(rev)
    assert grants.allowed("ab12cd34", grants.DEPLOY) is False

    rev_again = asyncio.run(srv.call_tool("revoke_deploy", {"ticket_ref": "ab12cd34"}))
    assert "had no permission to deploy to production" in str(rev_again)


def test_autoanswer_prompt_allows_deploy_only_when_permitted(tmp_path, monkeypatch):
    monkeypatch.setattr(grants, "GRANTS", tmp_path / "grants.json")
    saved = _use_temp_projects(monkeypatch, tmp_path, {
        "Portfolio": {"about": "site", "folders": []},
        "School": {"about": "school", "folders": []},
    })
    prompts = []

    class FakeProc:
        async def communicate(self):
            payload = json.dumps({"result": json.dumps({"answer": "ok", "basis": "docs", "needs_sanjar": False, "ask_sanjar": ""})}).encode()
            return payload, b""

    async def fake_exec(*cmd, **kw):
        prompts.append(cmd[2])
        return FakeProc()

    try:
        monkeypatch.setattr(autoanswer, "JARVIS_ENGINE", "claude")
        monkeypatch.setattr(autoanswer.memory, "recall_text", AsyncMock(return_value=""))
        monkeypatch.setattr(autoanswer.asyncio, "create_subprocess_exec", fake_exec)

        asyncio.run(autoanswer.answer(NS(project="Portfolio", ref="t1", title="Release", url="u"), "Can I deploy?", "..."))
        school = asyncio.run(autoanswer.answer(NS(project="School", ref="s1", title="Fix", url="u"), "Can I deploy?", "..."))

        assert "deploying tested releases for this project is allowed" in prompts[0]
        # not allowed: never answered for him (ticket 5e6b4fcc); no engine run, the lead asks him in its own words
        assert len(prompts) == 1 and school["needs_sanjar"] and not school["answer"]
    finally:
        _restore_projects(saved)


def test_theater_worker_prompt_requires_tailscale_preview_not_public_host(tmp_path, monkeypatch):
    monkeypatch.setattr(grants, "GRANTS", tmp_path / "grants.json")
    saved = _use_temp_projects(monkeypatch, tmp_path, {
        "Theater": {"about": "hall", "folders": ["backend/madaniyat_backend", "frontend/Design system pills"], "host": "namangan"},
    })
    try:
        t = Ticket(page_id="local:9", ref="th99", project="Theater", title="Update portal chart", status="", jarvis="", note="", sprint="", url="")
        prompt = runner._worker_prompt(t, runner.SHOTS)
        assert "deploy to production servers" in prompt
        assert "theater_preview.py start" in prompt
        assert "http://<tailscale-ip>:<port>" in prompt

        remote_note = runner._remote_worker_note(t, "satira")
        assert "theater_preview.py start" in remote_note
        assert "host_service.py" not in remote_note
        assert "https://<slug>.sanjarbek17.uz" not in remote_note
    finally:
        _restore_projects(saved)
