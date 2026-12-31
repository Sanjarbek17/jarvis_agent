import subprocess
from pathlib import Path

import pytest

from core import board, employees, localboard, teamwork
from core.runner import _worker_prompt


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(employees, "ROOT", tmp_path / "emp")
    monkeypatch.setattr(teamwork, "ROOT", tmp_path / "teams")
    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    monkeypatch.setattr("core.config.PROJECTS", {"A": {"local": True}, "B": {"local": True}}, raising=False)
    return tmp_path


def test_staff_loaded_and_resolve():
    assert {"designer", "builder", "tester", "researcher"} <= set(employees.staff())
    assert employees.resolve("Builder") == "builder" and employees.resolve("Programmer") == "builder" and employees.get("builder")["name"] == "Programmer" and employees.resolve("none") == ""
    with pytest.raises(ValueError):
        employees.resolve("nobody")


def test_ticket_assigned_runs_as_employee_and_memory_is_split_per_project(fresh):
    employees.remember("builder", "Sanjar likes short plain answers")
    employees.remember("builder", "uses sqlite", project="A")
    ta = localboard.add_ticket("A", "do a", "x", employee="builder")
    tb = localboard.add_ticket("B", "do b", "x", employee="builder")
    assert localboard.get(ta.ref).employee == "builder"
    pa = _worker_prompt(localboard.get(ta.ref), Path("/tmp/shots"))
    pb = _worker_prompt(localboard.get(tb.ref), Path("/tmp/shots"))
    assert "YOU ARE AN EMPLOYEE: Programmer" in pa and "uses sqlite" in pa
    assert "Sanjar likes short plain answers" in pb and "uses sqlite" not in pb      # same general, not A's notes
    plain = localboard.add_ticket("A", "plain", "x")
    assert plain.employee == "builder"                       # never anonymous (ticket abd14ccc)
    import dataclasses
    anon = dataclasses.replace(localboard.get(plain.ref), employee="")
    assert "EMPLOYEE" not in _worker_prompt(anon, Path("/tmp/shots"))


def test_status_busy_and_idle():
    rows = {r["id"]: r for r in employees.status([
        {"employee": "builder", "project": "A", "ref": "r1", "plain_title": "T", "step": "s", "plain_step": "Editing x",
         "started": 5.0, "host": "h"}, {"employee": "", "ref": "anon"}])}
    assert rows["builder"]["state"] == "busy" and rows["builder"]["ticket"] == "r1" and rows["builder"]["project"] == "A"
    assert rows["tester"]["state"] == "idle" and rows["tester"]["ticket"] == ""


def _git(repo, *a):
    r = subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_two_employees_one_piece_of_work_joined_without_overwrites(fresh):
    repo = fresh / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "config", "user.email", "t@t"), _git(repo, "config", "user.name", "t")
    (repo / "README").write_text("base\n")
    _git(repo, "add", "-A"), _git(repo, "commit", "-qm", "base")
    t = teamwork.launch("demo", "A", str(repo), "calc app", {"builder": "the engine", "builder-2": "the CLI"},
                        "Engine in engine.py, CLI in cli.py")
    assert localboard.get(t["tickets"]["builder"]).employee == "builder"
    integ = localboard.get(t["tickets"]["builder"])          # integrator = first member
    other = localboard.get(t["tickets"]["builder-2"])
    assert integ.after == other.ref and board.waits_for(integ) and not other.after
    teamwork.claim("demo", "builder", "engine.py")
    teamwork.claim("demo", "builder-2", "cli.py")
    with pytest.raises(ValueError):
        teamwork.claim("demo", "builder-2", "engine.py")     # overlapping claim refused
    teamwork.decide("demo", "builder", "engine exposes add(a, b)")
    teamwork.message("demo", "builder-2", "builder", "need add() name")
    assert "need add()" in teamwork.inbox("demo", "builder") and teamwork.inbox("demo", "builder") == ""
    for emp, fname, body in (("builder", "engine.py", "def add(a, b): return a + b\n"),
                             ("builder-2", "cli.py", "from engine import add\nprint(add(1, 2))\n")):
        _git(repo, "checkout", "-q", "-b", t["members"][emp]["branch"], "dev")
        (repo / fname).write_text(body)
        _git(repo, "add", "-A"), _git(repo, "commit", "-qm", emp)
        _git(repo, "checkout", "-q", "dev")
    assert teamwork.violations("demo", "builder", ["cli.py"]) == ["cli.py"]
    res = teamwork.join("demo")
    assert res["ok"], res
    assert (repo / "engine.py").read_text().startswith("def add") and (repo / "cli.py").exists()
    assert subprocess.run(["python3", "cli.py"], cwd=repo, capture_output=True, text=True).stdout.strip() == "3"


def test_join_refuses_a_part_that_touched_someone_elses_file(fresh):
    repo = fresh / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "config", "user.email", "t@t"), _git(repo, "config", "user.name", "t")
    (repo / "a.py").write_text("1\n")
    _git(repo, "add", "-A"), _git(repo, "commit", "-qm", "base")
    t = teamwork.create("x", "A", str(repo), "g", {"builder": "p1", "builder-2": "p2"})
    teamwork.claim("x", "builder", "a.py")
    teamwork.claim("x", "builder-2", "b.py")
    for emp, f in (("builder", "a.py"), ("builder-2", "a.py")):     # builder-2 overwrites builder's file
        _git(repo, "checkout", "-q", "-b", t["members"][emp]["branch"], "dev")
        (repo / f).write_text(emp + "\n")
        _git(repo, "commit", "-qam", emp)
        _git(repo, "checkout", "-q", "dev")
    res = teamwork.join("x")
    assert not res["ok"] and "builder-2 changed files that are not theirs: a.py" in res["problems"][0]


def test_multiple_after_refs_wait_for_all(fresh):
    a = localboard.add_ticket("A", "a", "")
    b = localboard.add_ticket("A", "b", "")
    c = localboard.add_ticket("A", "c", "", after=f"{a.ref},{b.ref}")
    localboard.set_fields(a.ref, jarvis="Done")
    assert board.waits_for(localboard.get(c.ref)) == f"ticket {b.ref} to finish"


def test_employees_endpoint(sign_in, monkeypatch):
    from starlette.testclient import TestClient
    from core import appserver
    sign_in("k")
    monkeypatch.setattr(appserver, "worker_status", lambda: {"workers": [
        {"employee": "tester", "project": "A", "ref": "r9", "title": "t", "step": "s", "started": 1.0}]})
    r = TestClient(appserver.app).get("/api/employees", headers={"Authorization": "Bearer k"})
    assert r.status_code == 200
    d = r.json()
    assert d["busy"] == 1 and {e["id"]: e["state"] for e in d["employees"]}["tester"] == "busy"


def test_employee_detail_endpoint(sign_in):
    from starlette.testclient import TestClient
    from core import appserver
    sign_in("k")
    c = TestClient(appserver.app)
    h = {"Authorization": "Bearer k"}
    r = c.get("/api/employees/builder", headers=h)
    assert r.status_code == 200
    d = r.json()
    assert d["id"] == "builder" and d["name"] and d["job"] and d["rules"]
    assert "note" in d["skills"] and "own" in d["skills"]
    assert "general" in d["memory"] and isinstance(d["memory"]["projects"], list)
    assert c.get("/api/employees/nobody", headers=h).status_code == 404
    assert c.get("/api/employees/builder").status_code == 401


def test_board_edit_queue_hands_idle_ticket_to_jarvis(fresh, monkeypatch, capsys):
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    import board as cli
    t = localboard.add_ticket("A", "idle", "x", queued=False)
    monkeypatch.setattr(sys, "argv", ["board.py", "edit", t.ref, "--employee", "designer", "--queue"])
    assert cli.main() == 0
    got = localboard.get(t.ref)
    assert got.jarvis == "Queued" and got.employee == "designer"
    assert cli.main() == 1            # already queued


def test_launch_order_build_join_test_and_from_a_server(fresh, monkeypatch):
    """Parts in parallel, integrator after all parts, tester after the integrator; launched on a server that doesn't
    run Jarvis, the tickets go to the main board through the relay, pinned to this server (ticket eeee1452)."""
    from core import relay
    sent = []

    def fake_post(url, path, data, timeout=60):
        sent.append((url, path, data))
        a = data["argv"]
        kw = {"project": a[1], "title": a[2], "body": data["stdin"], "queued": "--queue" in a, "employee": a[a.index("--employee") + 1],
              "after": a[a.index("--after") + 1] if "--after" in a else "", "host": a[a.index("--host") + 1] if "--host" in a else ""}
        return {"rc": 0, "out": localboard.add_ticket(kw.pop("project"), kw.pop("title"), kw.pop("body"), **kw).ref + "\n", "err": ""}

    monkeypatch.setattr(relay, "target_retrying", lambda *a, **k: "https://main")
    monkeypatch.setattr(relay, "node_name", lambda *a, **k: "namangan")
    monkeypatch.setattr(relay, "post", fake_post)
    repo = fresh / "repo"
    repo.mkdir()
    t = teamwork.launch("site", "A", str(repo), "a site", {"designer": "mockup", "builder": "page", "builder-2": "css", "tester": "check"},
                        "plan", integrator="builder", tester="tester")
    assert len(sent) == 4 and all(u == "https://main" and p == "/relay/board" for u, p, _ in sent)
    g = {e: localboard.get(r) for e, r in t["tickets"].items()}
    assert not g["designer"].after and not g["builder-2"].after                       # parts run in parallel
    assert set(g["builder"].after.split(",")) == {g["designer"].ref, g["builder-2"].ref}   # join waits for every part
    assert g["tester"].after == g["builder"].ref                                       # the check waits for the join
    assert all(x.employee == e and x.host == "namangan" and x.jarvis == "Queued" for e, x in g.items())
    with pytest.raises(ValueError):
        teamwork.launch("s2", "A", str(repo), "g", {"builder": "a", "tester": "b"}, "p", integrator="builder", tester="builder")


def test_every_filing_path_gets_an_employee(fresh):
    t = localboard.add_ticket("A", "Moji Inn: team improvement round led by the Game Designer", "x")
    assert t.employee == "game-designer"
    assert localboard.add_ticket("A", "fix the login bug", "x").employee == "builder"
    assert localboard.add_ticket("A", "x", "y", employee="tester").employee == "tester"   # explicit wins
    assert localboard.add_ticket("A", "Research which library to use", "x").employee == "researcher"


def test_staff_description_comes_from_config():
    d = employees.describe_staff()
    assert all(k in d for k in employees.staff()) and "game-designer" in d


def test_code_reviewer_is_on_the_staff_and_assignable():
    e = employees.get("code-reviewer")
    assert e and e["name"] == "Code Reviewer" and e["rules"]
    assert employees.resolve("Code Reviewer") == "code-reviewer"
    assert employees.pick("Code review of the web folder structure") == "code-reviewer"
    assert "code-reviewer" in employees.describe_staff()


def test_detail_has_full_rules_scrubbed_memory_and_no_invented_skills(fresh, monkeypatch):
    monkeypatch.setattr("core.memory._secret_values", lambda: ("hunter2secret",))
    employees.remember("builder", "key is hunter2secret ok")
    employees.remember("builder", "uses sqlite", project="Jarvis App")
    d = employees.detail("builder")
    assert d["rules"] == employees.get("builder")["rules"]
    assert "hunter2secret" not in d["memory"]["general"] and "[secret]" in d["memory"]["general"]
    assert d["memory"]["projects"][0]["project"] == "jarvis-app" and d["skills"]["own"] == []
    assert employees.detail("tester")["memory"] == {"general": "", "projects": []}
    assert employees.detail("nobody") is None


def _real(preamble_by, body):
    return f'Needed by ticket 1 "X", outside the part of the {preamble_by} who found it, so the lead files it here.\n\n{body}'


def test_pick_sends_code_work_to_the_builder_and_named_doers_to_theirs(monkeypatch):
    from core import employees
    monkeypatch.setattr(employees, "staff", lambda: {k: {"name": n, "job": "", "rules": []} for k, n in
        {"builder": "Builder", "tester": "Tester", "researcher": "Researcher"}.items()})
    cases = [
        ("Make the Jarvis tests independent of the machine's real folder links",
         _real("builder", "Make the tests independent. Verify on satira, since the runs didn't show these failures.")),
        ("Jarvis project: when Sanjar asks to see a result first, work must stop at that result",
         _real("builder", "Find out why 64ab55a1 was answered, then fix the cause. Verify it.")),
        ("In the website's Code Reviewer report view (`showReviews` in `web/app.js`), move \"All reviews\" onto its own line",
         _real("tester", "In `showReviews`, move it above the title.")),
        ("Add a pause action for a running ticket", _real("builder", "Add it so the Button can be added as in the mockup.")),
    ]
    for title, text in cases:
        assert employees.pick(title, text) == "builder", title
    assert employees.pick("A Tester should compare https://x.uz with the clip", _real("artist-3d", "A Tester should compare it.")) == "tester"
    assert employees.pick("Have a builder fix the thing", "verify and reproduce") == "builder"
    assert employees.pick("Verify the live site", "") == "tester"
    assert employees.pick("Fix the layout", "layout redesign mockup") == "builder"


def test_pick_doer_only_when_it_opens_and_specialists_win_what_they_make():
    from core import employees
    p = employees.pick
    assert p("Build our own crash-video analysis skill", _real("builder", "Write a report the 3d artist can build the scene from.")) == "builder"
    assert p("Design the Employees page: mockup", "Design it; the builder will build from your mockup afterwards.") == "designer"
    assert p("Fix the login form so the tester can check it") == "builder"
    assert p("Create a mockup of the new Employees page") == "designer"
    assert p("Make a 3D animation of the junction crash") == "artist-3d"
    assert p("Write a game design for the kanji puzzle") == "game-designer"
    assert p("Fix the layout") == "builder" and p("Add a pause action for a running ticket") == "builder"
    assert p("Tester: compare the Kia crossing with the reel") == "tester"
    assert p("Tester: find every mistake in the Spark crash scene") == "tester"
    assert p("Tester retest of the Spark movements") == "tester"
    assert p("Mockups for the new page") == "designer" and p("Rendering of the crash") == "artist-3d"


def test_pick_sends_crash_video_analysis_to_the_investigator_and_scenes_to_the_3d_artist():
    from core import employees
    assert "investigator" in employees.staff()
    assert employees.pick("Analyse the KIA K5 and Lacetti crash video") == "investigator"
    assert employees.pick("Dashcam footage of the junction crash: order of events and speeds") == "investigator"
    assert employees.pick("3D crash scene of the K5 and Lacetti collision") == "artist-3d"
    assert employees.pick("3D scene built from the crash video report") == "artist-3d"
    assert employees.pick("Review the footage upload page") == "builder"
    assert employees.pick("Fix the scene transition on the landing page") == "builder"
    assert employees.pick("Investigate the crash video upload failures") == "researcher"
    rules = " ".join(employees.get("investigator")["rules"])
    assert "crash-video-report" in rules and "UNRELIABLE" in rules


def test_guard_refuses_a_ticket_mixing_crash_video_analysis_with_building_the_scene():
    from core import employees
    both = employees.mixes_video_and_scene("Analyse the crash video and build the 3D scene", "Measure speeds, then model the scene.")
    assert "Investigator" in both and "after" in both
    assert employees.mixes_video_and_scene("Analyse the KIA K5 and Lacetti crash video") == ""
    assert employees.mixes_video_and_scene("3D crash scene of the K5 and Lacetti collision", "Build it from the checked report.") == ""
    assert "unchecked analysis" in " ".join(employees.get("artist-3d")["rules"])


def test_guard_lets_the_3d_artist_ticket_mention_an_existing_analysis_or_chain_after(tmp_path):
    from core import employees
    for t in ("Build the 3D scene from the checked video analysis report",
              "Make a 3D crash scene from the footage analysis of the Investigator"):
        assert employees.mixes_video_and_scene(t) == "", t
    mixed = "Analyse the crash video and build the 3D scene"
    assert employees.mixes_video_and_scene(mixed)
    assert employees.mixes_video_and_scene("Analyse the video, then build the 3D scene from the analysis")
    assert employees.mixes_video_and_scene(mixed, "", "abc12345") == ""


def test_crash_scene_ticket_needs_a_done_investigator_ticket_or_after(tmp_path):
    from types import SimpleNamespace as NS
    from core import employees
    inv_open = NS(ref="aaaa1111", employee="investigator", jarvis="Working")
    inv_done = NS(ref="bbbb2222", employee="investigator", jarvis="Done")
    other = NS(ref="cccc3333", employee="programmer", jarvis="Done")
    f = lambda tickets, after="", emp="artist-3d", title="Build the 3D scene of the crash video": \
        employees.scene_needs_analysis("Visualization", title, "", emp, after, tickets)
    assert "Investigator" in f([other])                      # no analysis at all: refused
    assert "Investigator" in f([inv_open])                   # analysis still running: refused
    assert f([inv_done]) == ""                               # a Done analysis on the project: fine
    assert f([inv_open], after="aaaa1111") == ""             # waits on the analysis: fine
    assert "Investigator" in f([inv_open], after="cccc3333")  # waits on some other ticket: refused
    assert f([other], emp="programmer") == ""                # not a 3D Artist ticket
    assert f([other], title="Fix the lighting in the lobby scene") == ""   # not about a crash video
    assert f([other], title="Render the scene for the intro video") == ""  # a video, but not a crash one


def test_pick_understands_the_programmer_name(monkeypatch):
    monkeypatch.setattr(employees, "staff", lambda: {k: {"name": n, "job": "", "rules": []} for k, n in
        {"builder": "Programmer", "builder-2": "Programmer 2", "tester": "Tester"}.items()})
    assert employees.pick("Have a programmer fix the thing", "") == "builder"
    assert employees.pick("Rework the export", "Work led by the Programmer.") == "builder"
    assert employees.pick("Programmer 2 should fix the export", "") == "builder-2"


def test_pick_keeps_file_chores_and_code_changes_with_the_builder(monkeypatch):
    """Ticket a16d3335: endings only on single words; "redesigned" and "add a layout" are not design work."""
    from core import employees
    p = employees.pick
    assert p("Copy videos 04 to 08 from the share to Crash videos/ on the Mac") == "builder"
    assert p("Download the crash videos to Sanjar's Mac") == "builder"
    assert p("Frontend: Jonli kuzatuv timeline stepper redesigned to match the new look") == "builder"
    assert p("Add a layout switch to the page") == "builder"
    assert p("Create a layout mockup of the Employees page") == "designer"
    assert p("Analyse the crash video") == "investigator" and p("Mockups for the new page") == "designer"
