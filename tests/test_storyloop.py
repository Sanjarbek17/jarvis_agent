"""Tests for the Echoes of the Valley Writer-Critic story loop (ticket edb39945)."""
import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from core import localboard, runner, storyloop, tools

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
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "dev")

    gd = repo / "game-design"
    (gd / "scenarios").mkdir(parents=True)
    (gd / "reviews").mkdir(parents=True)
    (gd / "00-overview.md").write_text("# Overview\nInitial seed.\n")
    (gd / "world-and-characters.md").write_text("# World\nInitial cast.\n")
    (gd / "vocabulary.md").write_text("# Vocabulary\n- mizu\n")
    (gd / "game-ideas.md").write_text("# Ideas\nInitial ideas.\n")
    (gd / "scenarios" / "01-wake-up-farm.md").write_text("# Scenario 01\nAwakening.\n")
    storyloop.save_state(repo, storyloop._default_state())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "add game-design baseline")
    _git(repo, "push", "origin", "dev")
    return repo


def _setup_board(monkeypatch, tmp_path: Path) -> None:
    from core import config
    pf = tmp_path / "projects.json"
    pf.write_text('{"Echoes of the Valley": {}}\n')   # an active project, whatever the real projects.json says (it is stopped)
    monkeypatch.setattr(config, "PROJECTS_FILE", pf)
    monkeypatch.setitem(config._projects, "mtime", 0.0)
    config.PROJECTS.clear()
    config.reload_projects()
    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    monkeypatch.setattr(localboard, "_ready", set())
    monkeypatch.setattr(storyloop, "RUNTIME_FILE", tmp_path / "story_loop_runtime.json")


def _good_scores(low: float = 9.5) -> dict[str, float]:
    return {d: low for d in storyloop.DIMENSIONS}


def test_full_writer_critic_loop_and_quality_bar(monkeypatch, tmp_path):
    _setup_board(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path)

    # Start round 1
    res = storyloop.start_loop(repo, max_rounds=4, min_rounds=2, focus="Deepen Kenji and the crest mystery")
    assert res["round"] == 1
    w1_ref = res["ticket_ref"]
    assert localboard.get(w1_ref).jarvis == "Queued"

    # Idempotency: cannot double-start while R1 Writer is active
    with pytest.raises(RuntimeError, match="already has an active ticket"):
        storyloop.start_loop(repo)

    # Round 1 Writer updates markdown and records step
    monkeypatch.setenv("JARVIS_OWNER", w1_ref)
    localboard.set_fields(w1_ref, jarvis="Working", status="In progress")
    (repo / "game-design" / "00-overview.md").write_text("# Overview\nExpanded R1 story.\n")
    rec_w1 = storyloop.record_writer(repo, "Expanded story bible and scenarios")
    assert rec_w1["next_phase"] == "critic"

    # Cannot queue next while dirty or unpushed
    with pytest.raises(RuntimeError, match="uncommitted changes"):
        storyloop.queue_next(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R1 writer")
    with pytest.raises(RuntimeError, match="not pushed to origin/dev"):
        storyloop.queue_next(repo)

    _git(repo, "push", "origin", "dev")
    q_c1 = storyloop.queue_next(repo)
    assert q_c1["queued"] and q_c1["phase"] == "critic"
    c1_ref = q_c1["ticket_ref"]

    # Runner holds Critic until Writer finishes
    r = runner.Runner(lambda *a: None)
    assert [t.ref for t in r.pick([localboard.get(c1_ref)])] == []
    localboard.set_fields(w1_ref, jarvis="Done", status="Done")
    assert [t.ref for t in r.pick([localboard.get(c1_ref)])] == [c1_ref]

    # Round 1 Critic tries EXTRAORDINARY early -> safeguard downgrades because round 1 < min_rounds 2
    monkeypatch.setenv("JARVIS_OWNER", c1_ref)
    localboard.set_fields(c1_ref, jarvis="Working", status="In progress")
    rev1 = repo / "game-design" / "reviews" / "round-01.md"
    rev1.write_text("# Round 1 Review\nGreat start, push Scenario 02 tension harder.\n")
    rec_c1 = storyloop.record_critic(
        repo,
        verdict="EXTRAORDINARY",
        scores=_good_scores(9.5),
        review_file="game-design/reviews/round-01.md",
        summary="Strong R1 but needs revision round",
    )
    assert rec_c1["status"] == "running"
    assert rec_c1["evaluation"]["effective_verdict"] == "REVISE"
    assert "min_rounds" in rec_c1["evaluation"]["reason"]
    assert rec_c1["next_round"] == 2
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R1 critic")
    _git(repo, "push", "origin", "dev")
    q_w2 = storyloop.queue_next(repo)
    w2_ref = q_w2["ticket_ref"]
    localboard.set_fields(c1_ref, jarvis="Done", status="Done")

    # Round 2 Writer -> Critic passes extraordinary quality bar
    monkeypatch.setenv("JARVIS_OWNER", w2_ref)
    localboard.set_fields(w2_ref, jarvis="Working", status="In progress")
    (repo / "game-design" / "scenarios" / "02-misty-path.md").write_text("# Scenario 02\nThe misty path.\n")
    storyloop.record_writer(repo, "Added Scenario 02 and deepened Kenji")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R2 writer")
    _git(repo, "push", "origin", "dev")
    c2_ref = storyloop.queue_next(repo)["ticket_ref"]
    localboard.set_fields(w2_ref, jarvis="Done", status="Done")

    monkeypatch.setenv("JARVIS_OWNER", c2_ref)
    localboard.set_fields(c2_ref, jarvis="Working", status="In progress")
    (repo / "game-design" / "reviews" / "round-02.md").write_text("# Round 2 Review\nExtraordinary!\n")
    rec_c2 = storyloop.record_critic(
        repo,
        verdict="EXTRAORDINARY",
        scores={
            "story_depth": 9.5,
            "scenario_craft": 9.3,
            "language_pedagogy": 9.2,
            "game_ideas": 9.4,
            "cohesion_consistency": 9.5,
            "extraordinary_factor": 9.6,
        },
        review_file="game-design/reviews/round-02.md",
        summary="Meets extraordinary bar across all criteria",
    )
    assert rec_c2["status"] == "passed"
    assert rec_c2["next_phase"] == "done"
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R2 critic pass")
    _git(repo, "push", "origin", "dev")
    end_q = storyloop.queue_next(repo)
    assert end_q["queued"] is False
    assert "passed" in storyloop.status_text(repo)


def test_quality_bar_rejects_low_scores_and_enforces_max_rounds(monkeypatch, tmp_path):
    _setup_board(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path)

    with pytest.raises(ValueError, match="max_rounds"):
        storyloop.start_loop(repo, max_rounds=storyloop.HARD_MAX_ROUNDS + 1)

    res = storyloop.start_loop(repo, max_rounds=2, min_rounds=2)
    w1_ref = res["ticket_ref"]
    monkeypatch.setenv("JARVIS_OWNER", w1_ref)
    storyloop.record_writer(repo, "R1 draft")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R1 w")
    _git(repo, "push", "origin", "dev")
    c1_ref = storyloop.queue_next(repo)["ticket_ref"]
    localboard.set_fields(w1_ref, jarvis="Done", status="Done")

    monkeypatch.setenv("JARVIS_OWNER", c1_ref)
    (repo / "game-design" / "reviews" / "round-01.md").write_text("# R1\nNeeds polish\n")
    storyloop.record_critic(
        repo,
        verdict="REVISE",
        scores=_good_scores(7.5),
        review_file="game-design/reviews/round-01.md",
        summary="Needs deeper arc",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R1 c")
    _git(repo, "push", "origin", "dev")
    w2_ref = storyloop.queue_next(repo)["ticket_ref"]
    localboard.set_fields(c1_ref, jarvis="Done", status="Done")

    # Round 2 reaches max_rounds=2 even if Critic scores one dimension 8.5 and says EXTRAORDINARY
    monkeypatch.setenv("JARVIS_OWNER", w2_ref)
    storyloop.record_writer(repo, "R2 update")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R2 w")
    _git(repo, "push", "origin", "dev")
    c2_ref = storyloop.queue_next(repo)["ticket_ref"]
    localboard.set_fields(w2_ref, jarvis="Done", status="Done")

    monkeypatch.setenv("JARVIS_OWNER", c2_ref)
    (repo / "game-design" / "reviews" / "round-02.md").write_text("# R2\nStill has one 8.5\n")
    scores = _good_scores(9.5)
    scores["game_ideas"] = 8.5
    rec_c2 = storyloop.record_critic(
        repo,
        verdict="EXTRAORDINARY",
        scores=scores,
        review_file="game-design/reviews/round-02.md",
        summary="One dimension below 9.0",
    )
    assert rec_c2["evaluation"]["effective_verdict"] == "REVISE"
    assert rec_c2["status"] == "max_rounds"
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R2 c")
    _git(repo, "push", "origin", "dev")
    assert storyloop.queue_next(repo)["queued"] is False


def test_story_loop_mcp_tool_start_status_stop(monkeypatch, tmp_path):
    _setup_board(monkeypatch, tmp_path)
    repo = _make_repo(tmp_path)
    monkeypatch.setattr(storyloop, "default_repo", lambda p=storyloop.DEFAULT_PROJECT: repo)
    monkeypatch.setattr(tools.board, "boards", lambda: {"Echoes of the Valley": "local"})
    monkeypatch.setattr(tools.localboard, "is_local", lambda p: p == "Echoes of the Valley")

    srv = tools.make_server("Test")
    start_out = asyncio.run(srv.call_tool("story_loop", {"action": "start", "max_rounds": 3, "min_rounds": 2}))
    txt = str(start_out)
    assert "Started Echoes of the Valley Writer-Critic story loop" in txt
    tickets = localboard.tickets("Echoes of the Valley")
    assert len(tickets) == 1 and tickets[0].jarvis == "Queued"

    status_out = asyncio.run(srv.call_tool("story_loop", {"action": "status"}))
    assert "round=1/3" in str(status_out)

    stop_out = asyncio.run(srv.call_tool("story_loop", {"action": "stop"}))
    assert "Stopped Echoes of the Valley story loop" in str(stop_out)
    assert localboard.get(tickets[0].ref).jarvis == ""


def test_story_loop_cli_status(tmp_path):
    repo = _make_repo(tmp_path)
    r = subprocess.run(
        [sys.executable, str(HERE / "scripts/story_loop.py"), "status", "--repo", str(repo)],
        cwd=str(HERE),
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    assert "status=idle" in r.stdout
