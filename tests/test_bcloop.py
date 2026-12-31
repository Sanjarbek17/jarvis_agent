"""Tests for the generic Builder-Critic loop (ticket 066f94ac)."""
import subprocess
from pathlib import Path

import pytest

from core import bcloop, localboard, runner, storyloop


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    bare = tmp_path / "o.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    repo = tmp_path / "proj"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "checkout", "-b", "dev")
    (repo / "README.md").write_text("x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "dev")
    return repo


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    monkeypatch.setattr(localboard, "_ready", set())
    monkeypatch.setattr(bcloop, "RUNTIME_FILE", tmp_path / "rt.json")
    return _repo(tmp_path)


def _scores(v):
    return {d: v for d in bcloop.DEFAULT_DIMENSIONS}


def _commit_push(repo, msg):
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    _git(repo, "push", "origin", "dev")


def test_full_loop(env, monkeypatch):
    repo = env
    res = bcloop.start_loop(repo, project="Proj", goal="Co-op two phone game", test_plan="two headless clients")
    slug = res["slug"]
    b1 = res["ticket_ref"]
    t = localboard.get(b1)
    assert t.title.startswith("[BC Loop co-op-two-phone-game R1/5] Builder")
    assert "two headless clients" in t.body if hasattr(t, "body") else True
    with pytest.raises(RuntimeError, match="already has an active ticket"):
        bcloop.start_loop(repo, project="Proj", goal="Co-op two phone game")

    # a second loop with another slug is independent
    other = bcloop.start_loop(repo, project="Proj", goal="Another", slug="other")
    assert other["ticket_ref"] != b1

    monkeypatch.setenv("JARVIS_OWNER", b1)
    localboard.set_fields(b1, jarvis="Working", status="In progress")
    with pytest.raises(RuntimeError, match="cannot record-critic"):
        bcloop.record_critic(repo, slug=slug, verdict="PASS", scores=_scores(9), review_file="x", summary="s")
    bcloop.record_builder(repo, "built it", slug=slug)
    with pytest.raises(RuntimeError, match="uncommitted"):
        bcloop.queue_next(repo, slug=slug)
    _commit_push(repo, "b1")
    c1 = bcloop.queue_next(repo, slug=slug)["ticket_ref"]
    # critic waits for builder
    r = runner.Runner(lambda *a: None)
    assert [x.ref for x in r.pick([localboard.get(c1)])] == []
    localboard.set_fields(b1, jarvis="Done", status="Done")
    assert [x.ref for x in r.pick([localboard.get(c1)])] == [c1]

    # round 1 PASS downgraded by min_rounds; missing dimension rejected
    monkeypatch.setenv("JARVIS_OWNER", c1)
    rev = repo / bcloop.review_rel(slug, 1)
    rev.parent.mkdir(parents=True, exist_ok=True)
    rev.write_text("# R1\nbug found\n")
    with pytest.raises(ValueError, match="missing score"):
        bcloop.record_critic(repo, slug=slug, verdict="PASS", scores={"functionality": 9}, review_file=bcloop.review_rel(slug, 1), summary="s")
    out = bcloop.record_critic(repo, slug=slug, verdict="PASS", scores=_scores(9.5),
                               review_file=bcloop.review_rel(slug, 1), summary="good start")
    assert out["evaluation"]["effective_verdict"] == "REVISE" and "min_rounds" in out["evaluation"]["reason"]
    assert out["next_round"] == 2 and out["next_phase"] == "builder"
    _commit_push(repo, "c1")
    b2 = bcloop.queue_next(repo, slug=slug)["ticket_ref"]
    localboard.set_fields(c1, jarvis="Done", status="Done")
    assert "round-01.md" in localboard.get(b2).text if hasattr(localboard.get(b2), "text") else True

    monkeypatch.setenv("JARVIS_OWNER", b2)
    localboard.set_fields(b2, jarvis="Working", status="In progress")
    bcloop.record_builder(repo, "fixed", slug=slug)
    _commit_push(repo, "b2")
    c2 = bcloop.queue_next(repo, slug=slug)["ticket_ref"]
    localboard.set_fields(b2, jarvis="Done", status="Done")
    monkeypatch.setenv("JARVIS_OWNER", c2)
    rev2 = repo / bcloop.review_rel(slug, 2)
    rev2.write_text("# R2\nall good\n")
    low = _scores(9.5)
    low["robustness"] = 7
    assert bcloop.record_critic(repo, slug=slug, verdict="PASS", scores=low, review_file=bcloop.review_rel(slug, 2),
                                summary="x")["status"] == "running"
    # that was R2 -> now R3 builder; finish quickly with another cycle
    st = bcloop.load_state(repo, slug)
    assert st["round"] == 3 and st["phase"] == "builder"
    st["phase"] = "critic"
    bcloop.save_state(repo, st)
    rev3 = repo / bcloop.review_rel(slug, 3)
    rev3.write_text("# R3\nok\n")
    fin = bcloop.record_critic(repo, slug=slug, verdict="PASS", scores=_scores(9), review_file=bcloop.review_rel(slug, 3), summary="done")
    assert fin["status"] == "passed"
    assert bcloop.queue_next(repo, slug=slug)["queued"] is False
    assert "passed" in bcloop.status_text(repo, slug=slug)


def test_max_rounds_and_stop(env):
    repo = env
    res = bcloop.start_loop(repo, project="Proj", goal="g", slug="g", max_rounds=1, min_rounds=1)
    bcloop.record_builder(repo, "b", slug="g")
    rev = repo / bcloop.review_rel("g", 1)
    rev.parent.mkdir(parents=True, exist_ok=True)
    rev.write_text("bad\n")
    out = bcloop.record_critic(repo, slug="g", verdict="REVISE", scores=_scores(4), review_file=bcloop.review_rel("g", 1), summary="s")
    assert out["status"] == "max_rounds"
    bcloop.stop_loop(repo, slug="g")
    assert bcloop.load_state(repo, "g")["status"] == "stopped"


def test_validation(env):
    with pytest.raises(ValueError, match="goal"):
        bcloop.start_loop(env, project="Proj", goal=" ")
    with pytest.raises(ValueError, match="max_rounds"):
        bcloop.start_loop(env, project="Proj", goal="g", max_rounds=99)
    with pytest.raises(ValueError, match="min_rounds"):
        bcloop.start_loop(env, project="Proj", goal="g", max_rounds=2, min_rounds=3)
    custom = bcloop.start_loop(env, project="Proj", goal="g", slug="c", dimensions=["Fun", "Sync lag"])
    assert bcloop.load_state(env, "c")["quality_bar"]["dimensions"] == ["fun", "sync_lag"]
    assert custom["ok"]


def test_remote_project_starts_without_local_repo(env, monkeypatch, tmp_path):
    """Project's repo lives on another server: start must not need a local git repo (ticket ee36d6c8)."""
    monkeypatch.setattr(bcloop, "NODE_NAME", "satira")   # the test host (andijon) would make "Far" local, not remote (ticket a7d01ee8)
    missing = tmp_path / "not-here"
    added = {}
    monkeypatch.setattr(bcloop, "_add_ticket", lambda state, title, body, after="", **k: added.update(state=state, body=body) or "abc123")
    monkeypatch.setattr(bcloop, "NODE_NAME", "satira")   # a node that is not the project's host, wherever the suite runs
    monkeypatch.setitem(bcloop.PROJECTS, "Far", {"host": "andijon", "folders": ["x"]})
    res = bcloop.start_loop(missing, project="Far", goal="Remote game", slug="r")
    assert res["remote"] and res["ticket_ref"] == "abc123" and not missing.exists()
    assert "bc_loop.py" in added["body"] and " init --repo . --slug r --state " in added["body"]
    assert added["state"]["host"] == "andijon"
    # the Builder side recreates the state in the real repo
    repo = env
    blob = added["body"].split("--state ")[1].split()[0]
    out = bcloop.init_state(repo, blob)
    assert out["created"] and bcloop.load_state(repo, "r")["round"] == 1
    assert not bcloop.init_state(repo, blob)["created"]
    with pytest.raises(ValueError):
        bcloop.start_loop(missing, project="Nohost", goal="g")


def test_start_follows_project_host_not_local_clone(env, monkeypatch):
    """A stale clone on this machine must not pull the state file here when the project lives elsewhere (ticket ec5f9efd)."""
    added = {}
    monkeypatch.setattr(bcloop, "_add_ticket", lambda state, title, body, after="", **k: added.update(state=state) or "r1")
    monkeypatch.setattr(bcloop, "NODE_NAME", "satira")
    monkeypatch.setitem(bcloop.PROJECTS, "Far", {"host": "andijon", "folders": ["x"]})
    res = bcloop.start_loop(env, project="Far", goal="G", slug="g")   # env is a real git clone here
    assert res["remote"] and added["state"]["host"] == "andijon" and not (env / bcloop.state_rel("g")).exists()
    # on the host itself it is a normal local loop
    monkeypatch.setattr(bcloop, "NODE_NAME", "andijon")
    res = bcloop.start_loop(env, project="Far", goal="G2", slug="g2")
    assert not res["remote"] and (env / bcloop.state_rel("g2")).exists()


def test_remote_stop_marker_stops_workers(env, monkeypatch):
    calls = []
    board = []

    def cli(argv, stdin=""):
        calls.append(argv)
        if argv[0] == "add":
            board.append(argv[2])
            return "m1"
        if argv[0] == "list":
            return "\n".join(f"m1 {t} — Done" for t in board)
        return ""
    monkeypatch.setattr(bcloop.storyloop, "_run_board_cli", cli)
    monkeypatch.setattr(bcloop, "_add_ticket", lambda *a, **k: "next")
    monkeypatch.setattr(bcloop, "_open_loop_ticket", lambda *a, **k: "")
    bcloop.start_loop(env, project="Proj", goal="g", slug="g")
    state = bcloop.load_state(env, "g")
    assert bcloop.stop_marker_at(state) == 0
    bcloop.mark_stopped("Proj", "g")
    assert bcloop.stop_marker_at(state)
    with pytest.raises(RuntimeError, match="stopped"):
        bcloop.record_builder(env, "b", slug="g")
    out = bcloop.queue_next(env, slug="g", skip_git_check=True)
    assert not out["queued"] and out["status"] == "stopped"
    # a restart of the same slug later is not affected by the old marker
    state["started_at"] = state["started_at"] + 100
    assert bcloop.stop_marker_at(state) == 0


def test_cli_path_is_home_relative_not_queueing_machine_absolute(monkeypatch):
    from pathlib import Path
    from core import bcloop
    monkeypatch.setattr(bcloop, "HERE", Path.home() / "dev/side_project/projects/jarvis")
    cmd = bcloop._cli()
    assert str(Path.home()) not in cmd
    assert cmd == ("$HOME/dev/side_project/projects/jarvis/.venv/bin/python "
                   "$HOME/dev/side_project/projects/jarvis/scripts/bc_loop.py")
    monkeypatch.setattr(bcloop, "HERE", Path("/opt/jarvis"))
    assert bcloop._cli().startswith("/opt/jarvis/.venv/bin/python /opt/jarvis/scripts/bc_loop.py")


def test_running_loop_without_open_ticket_is_not_an_end_and_gets_repaired(env, monkeypatch):
    """Ticket 745e8253: a builder recorded its step but never ran queue-next; the loop must be repaired, not reported."""
    import os
    import time
    from types import SimpleNamespace as T
    from core import reports
    repo = env
    monkeypatch.setattr(bcloop, "default_repo", lambda project: repo)
    monkeypatch.setattr(bcloop, "is_remote", lambda *a, **k: False)
    res = bcloop.start_loop(repo, project="Proj", goal="Piano game", slug="piano")
    b1 = res["ticket_ref"]
    monkeypatch.setenv("JARVIS_OWNER", b1)
    bcloop.record_builder(repo, "built", slug="piano")
    _commit_push(repo, "b1")
    localboard.set_fields(b1, jarvis="Done", status="Done")      # no queue-next: no Critic ticket
    card = localboard.get(b1)
    assert not reports.is_loop_end(card, localboard.tickets("Proj"))      # mid-loop: Sanjar hears nothing
    assert bcloop.repair_stalled("Proj", grace=3600) == []                 # state just changed: not raced
    old = time.time() - 600
    os.utime(repo / bcloop.state_rel("piano"), (old, old))
    out = bcloop.repair_stalled("Proj")
    assert len(out) == 1 and out[0]["queued"] and out[0]["phase"] == "critic"
    assert "Critic" in localboard.get(out[0]["ticket_ref"]).title
    assert bcloop.repair_stalled("Proj") == []                             # now it has an open ticket


def test_real_end_of_loop_is_reported(env, monkeypatch):
    from core import reports
    repo = env
    monkeypatch.setattr(bcloop, "default_repo", lambda project: repo)
    monkeypatch.setattr(bcloop, "is_remote", lambda *a, **k: False)
    res = bcloop.start_loop(repo, project="Proj", goal="Piano game", slug="piano")
    st = bcloop.load_state(repo, "piano")
    card = localboard.get(res["ticket_ref"])
    assert not reports.is_loop_end(card, [])
    st["status"] = "passed"
    bcloop.save_state(repo, st)
    assert reports.is_loop_end(card, [])
    st["status"] = "max_rounds"
    bcloop.save_state(repo, st)
    assert reports.is_loop_end(card, [])


def test_builder_prompt_says_record_does_not_queue():
    st = {"round": 3, "max_rounds": 5, "slug": "s", "project": "P", "goal": "g"}
    assert "does NOT create" in bcloop.build_builder_prompt(st)


def test_cut_off_loop_step_is_retried_not_done():
    assert runner.passing_cause(f"{runner.LOOP_CUT_OFF}: render running")


def test_on_end_ticket_released_only_when_loop_ends(env, monkeypatch):
    repo = env
    calls = []
    monkeypatch.setattr(storyloop, "_run_board_cli", lambda argv, stdin="": calls.append(argv) or "")
    state = {"on_end_ticket": "ABC123"}
    assert bcloop.release_on_end_ticket({}) == ""
    assert bcloop.release_on_end_ticket(state) == "abc123"
    assert calls == [["edit", "abc123", "--start-after", ""]]
    bcloop.start_loop(repo, project="Proj", goal="g", slug="g", max_rounds=1, min_rounds=1)
    st = bcloop.load_state(repo, "g")
    st["on_end_ticket"], st["status"], st["phase"] = "def456", "passed", "done"
    bcloop.save_state(repo, st)
    calls.clear()
    out = bcloop.queue_next(repo, slug="g", skip_git_check=True)
    assert out["queued"] is False and out["released"] == "def456"
    assert ["edit", "def456", "--start-after", ""] in calls
