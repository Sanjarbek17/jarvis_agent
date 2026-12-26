"""Tests for the Echoes of the Valley Scenario 01 Unity Builder-Critic loop (ticket 261b9fe6)."""
import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from core import localboard, runner, scenarioloop, tools

HERE = Path(__file__).parent.parent


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return r.stdout.strip()


def _make_repo(tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)

    repo = tmp_path / "echoes"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "checkout", "-b", "dev")
    (repo / "README.md").write_text("# Echoes\n")
    (repo / "Assets" / "Scenes").mkdir(parents=True)
    (repo / "Assets" / "Scripts").mkdir(parents=True)
    (repo / "Assets" / "Editor").mkdir(parents=True)
    (repo / "Screenshots").mkdir(parents=True)
    (repo / "Assets" / "Scenes" / "Scenario01.unity").write_text("%YAML 1.1\n")
    (repo / "Assets" / "Scripts" / "Scenario01Controller.cs").write_text("public class Scenario01Controller {}\n")
    (repo / "Assets" / "Editor" / "Scenario01Builder.cs").write_text("public static class Scenario01Builder {}\n")
    for name in ("01_awakening.png", "02_table_kenji.png", "03_morning_unlock.png"):
        (repo / "Screenshots" / name).write_bytes(b"\x89PNG\r\n\x1a\nfake")

    (repo / "game-design" / "scenarios").mkdir(parents=True)
    (repo / "game-design" / "scenario01-reviews").mkdir(parents=True)
    (repo / "game-design" / "vocabulary.md").write_text("# Vocabulary\n- mizu\n- kome\n- chawan\n")
    (repo / "game-design" / "scenarios" / "01-wake-up-farm.md").write_text("# Scenario 01\nAwakening.\n")
    scenarioloop.save_state(repo, scenarioloop._default_state())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "add scenario 01 baseline")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "dev")
    return repo


def _setup_board(monkeypatch, tmp_path: Path) -> None:
    from core import config
    pf = tmp_path / "projects.json"
    pf.write_text('{"Echoes of the Valley": {}}\n')   # an active project, whatever the real projects.json says (it is stopped)
    monkeypatch.setattr(config, "PROJECTS_FILE", pf)
    monkeypatch.setitem(config._projects, "mtime", 0.0)
    config.PROJECTS.clear()
    config.reload_projects()
    nodes_file = tmp_path / "nodes.json"
    nodes_file.write_text(
        '{"satira": {"user": "satira", "home": "/home/satira"}, "namangan": {}, "andijon": {}}\n'
    )
    monkeypatch.setattr(config, "NODES_FILE", nodes_file)
    monkeypatch.setattr(config, "_nodes", {"mtime": 0.0})
    config.reload_nodes()
    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    monkeypatch.setattr(localboard, "_ready", set())
    monkeypatch.setattr(scenarioloop, "RUNTIME_FILE", tmp_path / "scenario01_loop_runtime.json")


def _good_scores(low: float = 9.5) -> dict[str, float]:
    return {d: low for d in scenarioloop.DIMENSIONS}


def test_full_critic_builder_critic_finalize_loop(monkeypatch, tmp_path):
    _setup_board(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path)

    # Start loop -> immediately queues Round 1 Critic pinned to satira
    res = scenarioloop.start_loop(repo, max_rounds=4, min_rounds=2, focus="Audit 9527fe0 Scenario 01 build")
    assert res["round"] == 1
    assert res["phase"] == "critic"
    assert res["host"] == "satira"
    c1_ref = res["ticket_ref"]
    c1_ticket = localboard.get(c1_ref)
    assert c1_ticket.jarvis == "Queued"
    assert c1_ticket.host == "satira"
    assert "Scenario 01 ONLY" in localboard.details(c1_ref)["text"]

    # Idempotency: cannot double-start while R1 Critic is active
    with pytest.raises(RuntimeError, match="already has an active ticket"):
        scenarioloop.start_loop(repo)

    # Round 1 Critic tries EXTRAORDINARY early -> safeguard downgrades because round 1 < min_rounds 2
    monkeypatch.setenv("JARVIS_OWNER", c1_ref)
    localboard.set_fields(c1_ref, jarvis="Working", status="In progress")
    rev1 = repo / "game-design" / "scenario01-reviews" / "round-01.md"
    rev1.write_text("# R1 Audit\nMissing curiosity beat props & need scripted playtest.\n")
    rec_c1 = scenarioloop.record_critic(
        repo,
        verdict="EXTRAORDINARY",
        scores=_good_scores(9.5),
        review_file="game-design/scenario01-reviews/round-01.md",
        summary="Strong start but R1 < min_rounds and needs full beat playtest",
    )
    assert rec_c1["status"] == "running"
    assert rec_c1["next_phase"] == "builder"
    assert rec_c1["evaluation"]["effective_verdict"] == "REVISE"
    assert "min_rounds" in rec_c1["evaluation"]["reason"]

    # Cannot queue next while dirty or unpushed
    with pytest.raises(RuntimeError, match="uncommitted changes"):
        scenarioloop.queue_next(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R1 critic")
    with pytest.raises(RuntimeError, match="not pushed to origin/dev"):
        scenarioloop.queue_next(repo)

    _git(repo, "push", "origin", "dev")
    q_b1 = scenarioloop.queue_next(repo)
    assert q_b1["queued"] and q_b1["phase"] == "builder" and q_b1["host"] == "satira"
    b1_ref = q_b1["ticket_ref"]
    assert localboard.get(b1_ref).host == "satira"

    # Runner holds Builder until Critic finishes
    r = runner.Runner(lambda *a: None)
    assert [t.ref for t in r.pick([localboard.get(b1_ref)])] == []
    localboard.set_fields(c1_ref, jarvis="Done", status="Done")
    assert [t.ref for t in r.pick([localboard.get(b1_ref)])] == [b1_ref]

    # Round 1 Builder updates Unity files + screenshots and records step
    monkeypatch.setenv("JARVIS_OWNER", b1_ref)
    localboard.set_fields(b1_ref, jarvis="Working", status="In progress")
    (repo / "Assets" / "Scripts" / "Scenario01Controller.cs").write_text("// updated beat polish\n")
    (repo / "Screenshots" / "04_speech_comedy.png").write_bytes(b"\x89PNG\r\n\x1a\nfresh")
    rec_b1 = scenarioloop.record_builder(repo, "Polished beats, ran playtest, refreshed screenshots")
    assert rec_b1["next_round"] == 2
    assert rec_b1["next_phase"] == "critic"
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R1 builder")
    _git(repo, "push", "origin", "dev")
    q_c2 = scenarioloop.queue_next(repo)
    assert q_c2["queued"] and q_c2["phase"] == "critic" and q_c2["round"] == 2
    c2_ref = q_c2["ticket_ref"]
    localboard.set_fields(b1_ref, jarvis="Done", status="Done")

    # Round 2 Critic passes EXTRAORDINARY -> queues Finalize & Notify ticket pinned to satira
    monkeypatch.setenv("JARVIS_OWNER", c2_ref)
    localboard.set_fields(c2_ref, jarvis="Working", status="In progress")
    (repo / "game-design" / "scenario01-reviews" / "round-02.md").write_text("# R2 Audit\nExtraordinary!\n")
    rec_c2 = scenarioloop.record_critic(
        repo,
        verdict="EXTRAORDINARY",
        scores={
            "visual_realism_hdrp": 9.4,
            "story_fidelity": 9.5,
            "language_pedagogy": 9.6,
            "gameplay_playtest": 9.3,
            "ui_notebook_craft": 9.2,
            "extraordinary_factor": 9.5,
        },
        review_file="game-design/scenario01-reviews/round-02.md",
        summary="0 critical issues, extraordinary Scenario 01 fidelity",
        critical_issues=0,
    )
    assert rec_c2["status"] == "passed"
    assert rec_c2["next_phase"] == "finalize"
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R2 critic pass")
    _git(repo, "push", "origin", "dev")
    q_fin = scenarioloop.queue_next(repo)
    assert q_fin["queued"] and q_fin["phase"] == "finalize" and q_fin["host"] == "satira"
    fin_ref = q_fin["ticket_ref"]
    assert localboard.get(fin_ref).host == "satira"
    localboard.set_fields(c2_ref, jarvis="Done", status="Done")

    # Finalize records build & notification -> phase becomes done
    monkeypatch.setenv("JARVIS_OWNER", fin_ref)
    localboard.set_fields(fin_ref, jarvis="Working", status="In progress")
    rec_fin = scenarioloop.record_finalized(
        repo,
        build_path="/home/satira/echoes-scenario01-build/EchoesOfTheValley_Scenario01.x86_64",
        summary="Packaged Linux64 build and notified Sanjar on Telegram",
        notified=True,
    )
    assert rec_fin["phase"] == "done"
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "finalize scenario 01")
    _git(repo, "push", "origin", "dev")
    assert scenarioloop.queue_next(repo)["queued"] is False
    assert "passed" in scenarioloop.status_text(repo)


def test_quality_bar_rejects_critical_issues_and_enforces_max_rounds(monkeypatch, tmp_path):
    _setup_board(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path)

    with pytest.raises(ValueError, match="max_rounds"):
        scenarioloop.start_loop(repo, max_rounds=scenarioloop.HARD_MAX_ROUNDS + 1)

    res = scenarioloop.start_loop(repo, max_rounds=2, min_rounds=2)
    c1_ref = res["ticket_ref"]
    monkeypatch.setenv("JARVIS_OWNER", c1_ref)
    (repo / "game-design" / "scenario01-reviews" / "round-01.md").write_text("# R1\nClipping & soft-lock\n")
    rec_c1 = scenarioloop.record_critic(
        repo,
        verdict="REVISE",
        scores=_good_scores(7.0),
        review_file="game-design/scenario01-reviews/round-01.md",
        summary="Clipping in table beat",
        critical_issues=2,
    )
    assert rec_c1["next_phase"] == "builder"
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R1 c")
    _git(repo, "push", "origin", "dev")
    b1_ref = scenarioloop.queue_next(repo)["ticket_ref"]
    localboard.set_fields(c1_ref, jarvis="Done", status="Done")

    monkeypatch.setenv("JARVIS_OWNER", b1_ref)
    scenarioloop.record_builder(repo, "Fixed clipping")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R1 b")
    _git(repo, "push", "origin", "dev")
    c2_ref = scenarioloop.queue_next(repo)["ticket_ref"]
    localboard.set_fields(b1_ref, jarvis="Done", status="Done")

    # Round 2 has 1 critical issue -> downgraded even with high scores, hits max_rounds=2
    monkeypatch.setenv("JARVIS_OWNER", c2_ref)
    (repo / "game-design" / "scenario01-reviews" / "round-02.md").write_text("# R2\nOne critical remains\n")
    rec_c2 = scenarioloop.record_critic(
        repo,
        verdict="EXTRAORDINARY",
        scores=_good_scores(9.5),
        review_file="game-design/scenario01-reviews/round-02.md",
        summary="One critical issue left",
        critical_issues=1,
    )
    assert rec_c2["evaluation"]["effective_verdict"] == "REVISE"
    assert rec_c2["status"] == "max_rounds"
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R2 c")
    _git(repo, "push", "origin", "dev")
    assert scenarioloop.queue_next(repo)["queued"] is False


def test_scenario_loop_mcp_tool_and_cli_status(monkeypatch, tmp_path):
    _setup_board(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path)
    monkeypatch.setattr(scenarioloop, "default_repo", lambda p=scenarioloop.DEFAULT_PROJECT: repo)
    monkeypatch.setattr(tools.board, "boards", lambda: {"Echoes of the Valley": "local"})
    monkeypatch.setattr(tools.localboard, "is_local", lambda p: p == "Echoes of the Valley")

    srv = tools.make_server("Test")
    start_out = asyncio.run(srv.call_tool("scenario_loop", {"action": "start", "max_rounds": 3, "min_rounds": 2}))
    assert "Started Echoes of the Valley Scenario 01 Builder-Critic loop on satira" in str(start_out)
    tickets = localboard.tickets("Echoes of the Valley")
    assert len(tickets) == 1 and tickets[0].jarvis == "Queued" and tickets[0].host == "satira"

    status_out = asyncio.run(srv.call_tool("scenario_loop", {"action": "status"}))
    assert "round=1/3" in str(status_out)

    stop_out = asyncio.run(srv.call_tool("scenario_loop", {"action": "stop"}))
    assert "Stopped Echoes of the Valley Scenario 01 loop" in str(stop_out)
    assert localboard.get(tickets[0].ref).jarvis == ""

    r = subprocess.run(
        [sys.executable, str(HERE / "scripts/scenario_loop.py"), "status", "--repo", str(repo)],
        cwd=str(HERE),
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0
    assert "status=stopped" in r.stdout
