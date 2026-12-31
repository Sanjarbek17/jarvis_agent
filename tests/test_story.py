"""The story of one piece of work: linked tickets, results, pictures, Sanjar's decisions (ticket c66eff13)."""
from core import localboard, story


def _mk(project="P"):
    return localboard.add_ticket(project, "Design it", "Do the design.\n\nSanjar added (the app): He approved the mockup.", queued=False, employee="designer")


def test_alone_has_no_story():
    t = _mk()
    assert story.story(t.ref) is None


def test_chain_order_results_and_decisions(tmp_path, monkeypatch):
    monkeypatch.setattr(story, "SHOTS", tmp_path)
    a = _mk()
    b = localboard.add_ticket("P", "Build it", "Build.", queued=True, employee="builder", prev=a.ref)
    c = localboard.add_ticket("P", "Test it", "Test.", queued=True, employee="tester", after=b.ref)
    localboard.append_log(a.page_id, ["• said: working", "Jarvis Done: Mockups made.\n\nNotes in NAV.md"])
    localboard.update(a, jarvis="Done")
    (tmp_path / a.ref).mkdir()
    (tmp_path / a.ref / "desktop-d1-working.png").write_bytes(b"x")
    (tmp_path / a.ref / "notes.txt").write_text("no")
    for ref in (b.ref, c.ref, a.ref):               # any step of the chain gives the whole story
        s = story.story(ref)
        assert [x["ref"] for x in s["steps"]] == [a.ref, b.ref, c.ref]
    s = story.story(b.ref)["steps"]
    assert s[0]["jarvis"] == "Done" and s[0]["summary"].startswith("Mockups made.")
    assert [p["name"] for p in s[0]["pictures"]] == ["desktop-d1-working.png"]
    assert s[0]["pictures"][0]["label"] == "working"
    assert s[0]["decisions"][0]["text"] == "He approved the mockup."
    assert s[1]["waits_for"] == "" and s[2]["waits_for"] == b.ref
    assert s[1]["summary"] == "" and s[1]["pictures"] == [] and s[1]["decisions"] == []


def test_history_lists_own_tickets():
    t = _mk()
    assert [x["ref"] for x in story.history("designer")] == [t.ref]
    assert story.history("tester") == []
