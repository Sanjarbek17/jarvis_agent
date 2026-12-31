"""A finished ticket is not re-queued while another open ticket already carries its follow-up (tickets 6e115263, 02ae4ba8)."""
import asyncio
from types import SimpleNamespace as NS

from core import board, config, covered, localboard, origin, tools


def _server(monkeypatch, tmp_path):
    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    monkeypatch.setattr(localboard, "_ready", set())
    monkeypatch.setitem(config.PROJECTS, "Jarvis", {"folders": [], "local": True})
    monkeypatch.setattr(board, "boards", lambda: {"Jarvis": "local"})
    monkeypatch.setattr(origin, "FILE", tmp_path / "ticket_origin.json")
    tools.hooks.runner = NS(current={})
    return tools.make_server("Telegram")


def T(ref, title, status="", jarvis="", employee=""):
    return NS(ref=ref, title=title, status=status, jarvis=jarvis, employee=employee)


def test_covering_finds_open_ticket_naming_ref():
    ts = [T("5018f892", "Pin node name", jarvis="Done"),
          T("3245ed9a", "Finish merge of 5018f892 into dev", jarvis="Working"),
          T("aaaaaaaa", "Other", jarvis="Queued")]
    assert covered.covering("5018f892", ts, lambda t: "") == "3245ed9a"
    assert covered.covering("bbbbbbbb", ts, lambda t: "") == ""


def test_text_counts_and_finished_or_self_do_not():
    ts = [T("3245ed9a", "Merge", jarvis="Done"), T("c1c1c1c1", "x", jarvis="Queued")]
    assert covered.covering("5018f892", ts, lambda t: "please merge ticket 5018f892 into dev") == "c1c1c1c1"
    assert covered.covering("5018f892", [ts[0]], lambda t: "merge 5018f892") == ""
    assert covered.covering("5018f89", ts, lambda t: "merge 5018f892") == ""   # a ref is not a prefix match


def test_review_ticket_does_not_cover():
    ts = [T("rev00001", "Review: Finish merge of 5018f892", jarvis="Queued"),
          T("rev00002", "Check", jarvis="Queued", employee="code-reviewer")]
    assert covered.covering("5018f892", ts, lambda t: "review of ticket 5018f892, merge ok") == ""


def test_mere_mention_does_not_cover_and_mutual_mentions_both_queue():
    a, b = T("aaaaaaaa", "Phase 1", jarvis="To do"), T("bbbbbbbb", "Phase 2", jarvis="To do")
    text = {"aaaaaaaa": "builds on bbbbbbbb; merge later", "bbbbbbbb": "needs aaaaaaaa first\nmerge the rest"}
    assert covered.covering("aaaaaaaa", [a, b], lambda t: text[t.ref]) == ""
    assert covered.covering("bbbbbbbb", [a, b], lambda t: text[t.ref]) == ""


def test_queue_ticket_refuses_when_follow_up_exists(monkeypatch, tmp_path):
    s = _server(monkeypatch, tmp_path)
    ref = localboard.add_ticket("Jarvis", "Pin node name", "body", queued=False).ref
    localboard.update(localboard.get(ref), jarvis="Done")
    localboard.add_ticket("Jarvis", "Finish merge", f"merge ticket-{ref} into dev", queued=True)
    out = str(asyncio.run(s.call_tool("queue_ticket", {"project": "Jarvis", "ticket": ref})))
    assert "NOT queued" in out and "already names it" in out
    assert localboard.get(ref).jarvis == "Done"


def test_queue_ticket_ignores_open_review(monkeypatch, tmp_path):
    s = _server(monkeypatch, tmp_path)
    ref = localboard.add_ticket("Jarvis", "Pin node name", "body", queued=False).ref
    localboard.update(localboard.get(ref), jarvis="Done")
    localboard.add_ticket("Jarvis", "Review: Pin node name", f"review of ticket {ref}, merge into dev", queued=True)
    out = str(asyncio.run(s.call_tool("queue_ticket", {"project": "Jarvis", "ticket": ref})))
    assert "NOT queued" not in out


def test_add_to_ticket_refusal_forwards_addition(monkeypatch, tmp_path):
    s = _server(monkeypatch, tmp_path)
    ref = localboard.add_ticket("Jarvis", "Pin node name", "body", queued=False).ref
    localboard.update(localboard.get(ref), jarvis="Done")
    cover = localboard.add_ticket("Jarvis", "Finish merge", f"merge ticket-{ref} into dev", queued=True).ref
    out = str(asyncio.run(s.call_tool("add_to_ticket", {"project": "Jarvis", "ticket": ref,
                                                         "request": "also rename the node file"})))
    assert f"passed on to open ticket {cover}" in out and "isn't queued again" in out
    assert localboard.get(ref).jarvis == "Done"
    assert "rename the node file" in str(localboard.details(cover)["log"])


def test_worker_result_and_needs_me_lines_do_not_cover():
    t = T("7d0d289c", "Telegram jobs", jarvis="Queued")
    body = ("Do the auto-send.\n• running: x\nJarvis Needs me: ok\nNEEDS ME: Finish the login in ticket cfc9637d")
    assert covered.covering("cfc9637d", [t], lambda _: body) == ""
    assert covered.covering("cfc9637d", [t], lambda _: "NEEDS ME: Finish the login in ticket cfc9637d") == ""
    assert covered.covering("cfc9637d", [t], lambda _: "Sanjar answered: finish cfc9637d later") == ""
    assert covered.covering("cfc9637d", [t], lambda _: "Please finish ticket cfc9637d first") == "7d0d289c"


def test_ticket_not_with_jarvis_does_not_cover():
    assert covered.covering("5018f892", [T("c1c1c1c1", "Finish merge of 5018f892", jarvis="")], lambda t: "") == ""


def test_word_boundary():
    t = T("c1c1c1c1", "Work completely (ec9bbcf3)", jarvis="Queued")
    assert covered.covering("ec9bbcf3", [t], lambda _: "") == ""
    assert covered.covering("ec9bbcf3", [T("c1c1c1c1", "Complete ec9bbcf3", jarvis="Queued")], lambda _: "") == "c1c1c1c1"

def _scene_run(monkeypatch, tmp_path):
    s = _server(monkeypatch, tmp_path)
    return lambda name, **a: str(asyncio.run(s.call_tool(name, {"project": "Jarvis", **a})))


_SCENE = dict(task="Build the 3D scene of the crash video", request="Build the crash scene from the report.",
              done_when="Scene renders.", employee="artist-3d", refile=True)


def test_queue_ticket_refuses_crash_scene_without_analysis(monkeypatch, tmp_path):
    run = _scene_run(monkeypatch, tmp_path)
    ref = localboard.add_ticket("Jarvis", "Build the 3D scene of the crash video", "Use the report.",
                                queued=False, employee="artist-3d").ref
    assert "no Investigator ticket" in run("queue_ticket", ticket=ref)
    assert localboard.get(ref).jarvis != "Queued"


def test_queue_ticket_allows_crash_scene_with_after(monkeypatch, tmp_path):
    run = _scene_run(monkeypatch, tmp_path)
    ref = localboard.add_ticket("Jarvis", "Build the 3D scene of the crash video", "Use the report.",
                                queued=False, employee="artist-3d").ref
    inv = localboard.add_ticket("Jarvis", "Analyse the crash video", "measure", queued=False, employee="investigator").ref
    localboard.set_fields(ref, after=inv)
    assert "Queued" in run("queue_ticket", ticket=ref)


def test_add_task_crash_scene_refused_then_filed_with_after_stored_at_creation(monkeypatch, tmp_path):
    run = _scene_run(monkeypatch, tmp_path)
    inv = localboard.add_ticket("Jarvis", "Analyse the crash video", "measure", queued=False, employee="investigator").ref
    assert "no Investigator ticket" in run("add_task", **_SCENE)
    assert "Added ticket" in run("add_task", after=inv, **_SCENE)
    t = [x for x in localboard.tickets("Jarvis") if x.title == _SCENE["task"]][0]
    assert t.after == inv and t.jarvis == "Queued"


def test_add_task_crash_scene_after_must_name_an_investigator_ticket(monkeypatch, tmp_path):
    run = _scene_run(monkeypatch, tmp_path)
    other = localboard.add_ticket("Jarvis", "Fix the lobby lights", "x", queued=False, employee="programmer").ref
    assert "no Investigator ticket" in run("add_task", after=other, **_SCENE)


def test_add_task_refuses_after_on_a_board_that_is_not_local(monkeypatch, tmp_path):
    run = _scene_run(monkeypatch, tmp_path)
    monkeypatch.setattr(localboard, "is_local", lambda p: False)
    out = run("add_task", task="Fix the lights", request="Fix the lights.", done_when="Lit.", after="aaaa1111", refile=True)
    assert "can't wait on another one" in out
