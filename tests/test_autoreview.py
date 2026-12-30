"""The Code Reviewer reviews on its own, once, and never loops (ticket c015af84)."""
import asyncio
from types import SimpleNamespace

import pytest

from core import autoreview


def T(ref, project="P", employee="builder", title="Do a thing"):
    return SimpleNamespace(ref=ref, project=project, employee=employee, title=title)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(autoreview, "FILE", tmp_path / "ar.json")
    monkeypatch.setattr(autoreview, "project_stopped", lambda p: "stopped" if p == "Dead" else "")
    monkeypatch.setattr(autoreview, "project_dirs", lambda p: [tmp_path])
    added = []
    n = iter(range(1, 100))

    async def add_ticket(project, title, text, source, queued=True, employee="", **k):
        t = SimpleNamespace(ref=f"n{next(n)}", project=project, title=title, text=text, employee=employee)
        added.append(t)
        return t
    monkeypatch.setattr(autoreview.board, "add_ticket", add_ticket)
    return SimpleNamespace(added=added, changed={})


def run(env, card, result="ok"):
    return asyncio.run(autoreview.after_done(card, result, changed=lambda p, ref: env.changed.get(ref, [])))


def test_code_ticket_queues_exactly_one_review(env):
    env.changed["a"] = ["repo/x.py"]
    r = run(env, T("a"))
    assert r.employee == "code-reviewer" and r.project == "P" and "repo/x.py" in r.text
    assert run(env, T("a")) is None                # the same ticket again: still one
    assert len(env.added) == 1


def test_no_code_or_stopped_or_reviewer_queue_nothing(env):
    assert run(env, T("b")) is None                              # no code changed
    env.changed["c"] = ["r/y.py"]
    assert run(env, T("c", project="Dead")) is None              # stopped project
    assert run(env, T("c", employee="code-reviewer")) is None    # hand-assigned reviewer ticket
    assert env.added == []


def test_whole_structure_only_first_time_per_project(env):
    env.changed.update(a=["r/a.py"], b=["r/b.py"], c=["r/c.py"])
    first, second, other = run(env, T("a")), run(env, T("b")), run(env, T("c", project="Q"))
    assert "whole folder structure" in first.text
    assert "whole folder structure" not in second.text
    assert "whole folder structure" in other.text


def test_clean_review_is_silent_and_files_nothing(env):
    env.changed["a"] = ["r/a.py"]
    rev = run(env, T("a"))
    card = T(rev.ref, employee="code-reviewer")
    done = "Looks fine.\nVERDICT: CLEAN"
    assert autoreview.silent(card, done)
    assert run(env, card, done) is None
    assert len(env.added) == 1


def test_problems_file_a_builder_fix_then_one_check_then_end(env):
    env.changed["a"] = ["r/a.py"]
    rev = run(env, T("a"))
    result = "Two issues.\nVERDICT: PROBLEMS\n- web/a.py: split the 300-line function\n- web/b.py: duplicate of a.py:10"
    rcard = T(rev.ref, employee="code-reviewer")
    assert not autoreview.silent(rcard, result)
    fix = run(env, rcard, result)
    assert fix.employee == "builder" and fix.project == "P" and "web/a.py: split" in fix.text
    # the builder finishes the fix with code: exactly one check
    env.changed[fix.ref] = ["r/a.py"]
    check = run(env, T(fix.ref))
    assert check.employee == "code-reviewer" and "LAST step" in check.text
    # the check finds a problem: recorded in its report, nothing more is queued
    ccard = T(check.ref, employee="code-reviewer")
    assert run(env, ccard, "VERDICT: PROBLEMS\n- a.py: still bad") is None
    assert not autoreview.silent(ccard, "VERDICT: PROBLEMS\n- a.py: still bad")
    assert autoreview.silent(ccard, "VERDICT: CLEAN")
    assert [t.employee for t in env.added] == ["code-reviewer", "builder", "code-reviewer"]


def test_fix_without_code_gets_no_check_and_missing_verdict_files_nothing(env):
    env.changed["a"] = ["r/a.py"]
    rev = run(env, T("a"))
    rcard = T(rev.ref, employee="code-reviewer")
    assert run(env, rcard, "I looked around") is None
    assert not autoreview.silent(rcard, "I looked around")
    assert run(env, rcard, "VERDICT: PROBLEMS\nnothing concrete") is None


def test_changed_code_reads_real_git(tmp_path, monkeypatch):
    import subprocess
    g = lambda *a: subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True)
    g("init", "-q"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
    (tmp_path / "a.py").write_text("x=1\n"); (tmp_path / "n.md").write_text("hi\n")
    g("add", "."); g("commit", "-qm", "work (ticket abcd1234)")
    (tmp_path / "b.py").write_text("y=1\n"); g("add", "."); g("commit", "-qm", "other")
    monkeypatch.setattr(autoreview, "project_dirs", lambda p: [tmp_path])
    assert autoreview.changed_code("P", "abcd1234") == [f"{tmp_path.name}/a.py"]
    assert autoreview.changed_code("P", "ffffffff") == []


def test_done_result_reaches_sanjar_before_the_review_is_queued(monkeypatch):
    """The runner sends the result first, then queues the review (source order)."""
    import inspect
    from core import runner
    src = inspect.getsource(runner.Runner._run_ticket)
    assert src.index("await self.notify(card, kind, question or result, photos)") < src.index("autoreview.after_done")
