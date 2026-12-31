"""A stopped worker's edits in the main checkout are saved on a branch, not left to block merges (ticket b874cfda)."""
import subprocess
from pathlib import Path

from core import parkwork


def g(repo, *a):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                          capture_output=True, text=True, check=True).stdout


def make(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    g(repo, "init", "-q", "-b", "dev")
    (repo / "a.py").write_text("one\n")
    g(repo, "add", "-A")
    g(repo, "commit", "-q", "-m", "x")
    return repo


def test_dirty_checkout_is_parked_and_clean(tmp_path):
    repo = make(tmp_path)
    (repo / "a.py").write_text("two\n")
    (repo / "new.py").write_text("n\n")
    note = parkwork.park_unfinished(repo, "abc12345")
    assert "ticket-abc12345-unfinished" in note
    assert g(repo, "status", "--porcelain") == ""
    assert g(repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "dev"
    assert g(repo, "show", "ticket-abc12345-unfinished:a.py") == "two\n"
    assert g(repo, "show", "ticket-abc12345-unfinished:new.py") == "n\n"
    assert (repo / "a.py").read_text() == "one\n"      # dev itself is untouched


def test_clean_checkout_is_left_alone(tmp_path):
    repo = make(tmp_path)
    assert parkwork.park_unfinished(repo, "abc12345") == ""
    assert "unfinished" not in g(repo, "branch")


def test_second_park_does_not_overwrite_first(tmp_path):
    repo = make(tmp_path)
    (repo / "a.py").write_text("two\n")
    parkwork.park_unfinished(repo, "abc12345")
    (repo / "a.py").write_text("three\n")
    parkwork.park_unfinished(repo, "abc12345")
    assert g(repo, "show", "ticket-abc12345-unfinished:a.py") == "two\n"
    assert g(repo, "show", "ticket-abc12345-unfinished-2:a.py") == "three\n"


def test_node_cleanup_parks_only_when_asked(tmp_path, monkeypatch):
    import json
    from scripts import node_agent as na
    repo = make(tmp_path)
    (repo / "a.py").write_text("two\n")
    reg = tmp_path / "workers.json"
    reg.write_text(json.dumps({"abc12345": {"pid": 0, "cwd": str(repo), "worktrees": []}}))
    monkeypatch.setattr(na, "REMOTE_WORKERS", reg)
    monkeypatch.setattr(na, "_entry_alive", lambda w: False)
    assert na.worker_cleanup("abc12345", True, False, 0)["kept"] == []      # a finished worker: nothing touched
    assert g(repo, "status", "--porcelain").strip()
    reg.write_text(json.dumps({"abc12345": {"pid": 0, "cwd": str(repo), "worktrees": []}}))   # entry was dropped
    out = na.worker_cleanup("abc12345", True, False, 0, park=True)          # a stopped one: edits saved
    assert any("ticket-abc12345-unfinished" in k for k in out["kept"])
    assert g(repo, "status", "--porcelain") == ""


def test_third_park_for_the_same_ticket_gets_its_own_branch(tmp_path):
    repo = make(tmp_path)
    for i in range(3):
        (repo / "a.py").write_text(f"v{i}\n")
        parkwork.park_unfinished(repo, "abc12345")
    assert {"ticket-abc12345-unfinished", "ticket-abc12345-unfinished-2", "ticket-abc12345-unfinished-3"} <= set(
        g(repo, "branch", "--format=%(refname:short)").split())


def test_dev_busy_in_another_worktree_is_reported_not_hidden(tmp_path):
    repo = make(tmp_path)
    g(repo, "checkout", "-q", "-b", "side")
    g(repo, "worktree", "add", "-q", str(tmp_path / "wt"), "dev")        # dev is now taken elsewhere
    (repo / "a.py").write_text("two\n")
    note = parkwork.park_unfinished(repo, "abc12345")
    assert "could not go back on dev" in note and "is on ticket-abc12345-unfinished" in note
