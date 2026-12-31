"""Chain of command (ticket 5e6b4fcc): employees go only to the lead; only the lead talks to Sanjar."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from core import autoanswer, employees, runner

CARD = NS(project="Jarvis", ref="abc", title="Do a thing", url="u", employee="builder")


def _runner(monkeypatch, tmp_path):
    r = runner.Runner.__new__(runner.Runner)
    r.finished = {}
    r._write = AsyncMock()
    r.notify = AsyncMock()
    monkeypatch.setattr(runner, "AUTO_ANSWERS", tmp_path / "aa.json")
    return r


def test_settled_question_is_answered_by_the_lead_without_messaging_sanjar(monkeypatch, tmp_path):
    r = _runner(monkeypatch, tmp_path)
    monkeypatch.setattr(autoanswer, "answer", AsyncMock(return_value={"answer": "Use sqlite.", "basis": "memory", "needs_sanjar": False, "ask_sanjar": ""}))
    assert asyncio.run(r._auto_answer(CARD, "Which db?", "r")) is True
    r.notify.assert_not_called()
    assert r._write.call_args.kwargs["jarvis"] == "Queued"


def test_unsettled_question_reaches_sanjar_once_in_the_leads_words(monkeypatch, tmp_path):
    r = _runner(monkeypatch, tmp_path)
    monkeypatch.setattr(autoanswer.memory, "recall_text", AsyncMock(return_value="He prefers short answers."))
    got = AsyncMock(return_value={"answer": "", "basis": "", "needs_sanjar": True,
                                  "ask_sanjar": asyncio.run(autoanswer.lead_words(CARD, "RAW employee text?"))})
    monkeypatch.setattr(autoanswer, "answer", got)
    assert asyncio.run(r._auto_answer(CARD, "RAW employee text?", "r")) is True
    r.notify.assert_called_once()
    msg = r.notify.call_args.args[2]
    assert msg.startswith("Sanjar, ") and "Do a thing" in msg and "short answers" in msg and "Programmer" in msg


def test_permission_questions_always_reach_him_and_are_never_answered(monkeypatch):
    monkeypatch.setattr(autoanswer, "project_deploy_allowed", lambda p: False)
    monkeypatch.setattr(autoanswer.memory, "recall_text", AsyncMock(return_value=""))
    theater = NS(project="Theater", ref="abc", title="Do a thing", url="u", employee="builder")   # real users: deploys stay his
    for q, card in (("May I deploy to production?", theater), ("Can I push to main?", CARD),
                    ("I need the payment password", CARD), ("May I delete the real data?", CARD)):
        got = asyncio.run(autoanswer.answer(card, q, "r"))      # no engine is run: decided before it
        assert got["needs_sanjar"] and not got["answer"] and got["ask_sanjar"].startswith("Sanjar, ")


def test_when_the_lead_cannot_answer_sanjar_still_hears_the_lead_not_the_employee(monkeypatch, tmp_path):
    r = _runner(monkeypatch, tmp_path)
    monkeypatch.setattr(autoanswer, "answer", AsyncMock(return_value=None))
    assert asyncio.run(r._auto_answer(CARD, "q?", "r")) is False      # the runner then words it as the lead
    monkeypatch.setattr(autoanswer.memory, "recall_text", AsyncMock(return_value=""))
    assert asyncio.run(autoanswer.lead_words(CARD, "q?")).startswith("Sanjar, for")


def test_employee_questions_ignore_a_project_that_turns_auto_answer_off(monkeypatch):
    monkeypatch.setattr(autoanswer, "PROJECTS", {"Jarvis": {"auto_answer": False}})
    monkeypatch.setattr(autoanswer, "reload_projects", lambda: None)
    assert autoanswer.enabled("Jarvis") is False and autoanswer.enabled("Jarvis", "builder") is True


def test_work_outside_an_employees_part_reaches_the_lead_and_is_filed(monkeypatch, tmp_path):
    r = _runner(monkeypatch, tmp_path)
    clean, items = employees.split_handoffs("Done.\n- HANDOFF: The API needs a /health route. Owned by builder-2.\nNEEDS ME: nothing")
    assert items == ["The API needs a /health route. Owned by builder-2."] and "HANDOFF" not in clean
    add = AsyncMock(return_value=NS(ref="new1"))
    monkeypatch.setattr(runner.board, "add_ticket", add)
    made = asyncio.run(r._file_handoffs(CARD, items))
    assert len(made) == 1 and add.call_args.kwargs["queued"] is True and add.call_args.kwargs["employee"] == "builder-2"


def test_profile_rules_and_prompt_say_who_the_owner_is(monkeypatch):
    rule = employees.get("builder")["rules"][0]
    assert "never Sanjar" in rule and "HANDOFF" in rule
    block = employees.prompt_block("builder", "Jarvis", decisions="Use sqlite.")
    assert "Only the lead talks to Sanjar" in block
    assert "Use sqlite." in block and "HANDOFF:" in block


def test_employee_prompt_has_no_send_file_instruction():
    t = NS(employee="builder", ref="r")
    assert "send_file.py" not in runner._send_file_note(t)
    assert "send_file.py" in runner._send_file_note(NS(employee="", ref="r"))


def test_answer_wraps_an_empty_ask_sanjar_through_lead_words(monkeypatch):
    class Proc:
        async def communicate(self):
            return json.dumps({"result": '{"answer": "", "needs_sanjar": true, "ask_sanjar": ""}'}).encode(), b""

    async def fake_exec(*a, **k):
        return Proc()
    monkeypatch.setattr(autoanswer.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(autoanswer, "reload_projects", lambda: None)
    monkeypatch.setattr(autoanswer, "project_deploy_allowed", lambda p: False)
    monkeypatch.setattr(autoanswer.memory, "recall_text", AsyncMock(return_value=""))
    monkeypatch.setattr(autoanswer, "lead_words", AsyncMock(return_value="Sanjar, the lead asks."))
    got = asyncio.run(autoanswer.answer(CARD, "Which colour?", "r"))
    assert got["needs_sanjar"] and got["ask_sanjar"] == "Sanjar, the lead asks."


def test_permission_regex_is_narrow(monkeypatch):
    monkeypatch.setattr(autoanswer, "project_deploy_allowed", lambda p: False)
    assert not autoanswer.is_permission("Should the main function return an int?")
    assert not autoanswer.is_permission("Is the master branch of the fork stale?")
    assert autoanswer.is_permission("Can I push to main?") and autoanswer.is_permission("Merge into master now?")


def test_handoff_title_keeps_dots_inside_words():
    assert runner._handoff_title("Fix v2.1 API. Then more.") == "Fix v2.1 API"
    assert len(runner._handoff_title("x" * 300)) == 100


def test_a_rerun_does_not_file_the_same_handoff_twice(monkeypatch, tmp_path):
    r = _runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "HANDOFFS_FILED", tmp_path / "h.json")
    add = AsyncMock(return_value=NS(ref="new1"))
    monkeypatch.setattr(runner.board, "add_ticket", add)
    asyncio.run(r._file_handoffs(CARD, ["Need /health."]))
    asyncio.run(r._file_handoffs(CARD, ["Need /health."]))
    assert add.call_count == 1


REAL_NOISE = [
    "If 4dc94a37 fails or is stopped, it needs re-running before `cb2edad0` can start.",
    "if `4dc94a37` ends failed or stopped, the lead should re-queue it",
    "If `4dc94a37` ends failed or stopped, the lead should re-queue it so `cb2edad0` can start. The lead should also check `4dc94a37`'s status again after it finishes.",
]


def test_conditional_and_lead_notes_from_real_reports_are_not_tickets(monkeypatch, tmp_path):
    r = _runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "HANDOFFS_FILED", tmp_path / "h.json")
    monkeypatch.setattr(runner.board, "all_tickets", AsyncMock(return_value=[]))
    add = AsyncMock(return_value=NS(ref="new1"))
    monkeypatch.setattr(runner.board, "add_ticket", add)
    asyncio.run(r._file_handoffs(CARD, REAL_NOISE))
    assert add.call_count == 0


def test_a_handoff_repeating_an_existing_ticket_is_not_filed(monkeypatch, tmp_path):
    r = _runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "HANDOFFS_FILED", tmp_path / "h.json")
    monkeypatch.setattr(runner.board, "all_tickets", AsyncMock(return_value=[
        NS(title="Tester: retest the Spark crash movements after ticket 4dc94a37 is merged into dev", status="To do", jarvis="Queued")]))
    add = AsyncMock(return_value=NS(ref="new1"))
    monkeypatch.setattr(runner.board, "add_ticket", add)
    asyncio.run(r._file_handoffs(CARD, ["File a Tester retest of the Spark crash movements after 4dc94a37 is merged into dev"]))
    assert add.call_count == 0


def test_a_genuine_follow_up_is_still_filed(monkeypatch, tmp_path):
    r = _runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "HANDOFFS_FILED", tmp_path / "h.json")
    monkeypatch.setattr(runner.board, "all_tickets", AsyncMock(return_value=[NS(title="Tester: retest the Spark crash")]))
    add = AsyncMock(return_value=NS(ref="new1"))
    monkeypatch.setattr(runner.board, "add_ticket", add)
    asyncio.run(r._file_handoffs(CARD, ["Fix the null crash in api/health.py when the DB is down: it returns 500 instead of 503."]))
    assert add.call_count == 1


def test_a_conditional_bug_report_is_still_filed(monkeypatch, tmp_path):
    r = _runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "HANDOFFS_FILED", tmp_path / "h.json")
    monkeypatch.setattr(runner.board, "all_tickets", AsyncMock(return_value=[]))
    add = AsyncMock(return_value=NS(ref="new1"))
    monkeypatch.setattr(runner.board, "add_ticket", add)
    asyncio.run(r._file_handoffs(CARD, ["If the DB is down, /health returns 500 instead of 503: fix it.",
                                        "When the cache expires the API returns stale data; fix the TTL in api/cache.py"]))
    assert add.call_count == 2


def test_an_old_done_ticket_does_not_hide_a_new_bug(monkeypatch, tmp_path):
    r = _runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "HANDOFFS_FILED", tmp_path / "h.json")
    monkeypatch.setattr(runner.board, "all_tickets", AsyncMock(return_value=[
        NS(title="Fix the Spark crash movements retest", status="Done", jarvis="Done", edited="2020-01-01T00:00:00Z")]))
    add = AsyncMock(return_value=NS(ref="new1"))
    monkeypatch.setattr(runner.board, "add_ticket", add)
    asyncio.run(r._file_handoffs(CARD, ["Fix the Spark crash movements retest again"]))
    assert add.call_count == 1


def test_a_short_item_is_not_swallowed_by_a_long_title():
    # a long item that merely contains a short title's words is new work (the old min() divisor matched it)
    assert not employees.repeats("Rewrite the spark crash movements exporter with caching and new pagination", ["Spark crash movements"])
    assert employees.repeats("Retest spark crash movements", ["Tester: retest spark crash movements after merge"])


def test_a_researchers_code_handoff_goes_to_the_builder_not_back_to_the_researcher(monkeypatch, tmp_path):
    r = _runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "HANDOFFS_FILED", tmp_path / "h.json")
    add = AsyncMock(return_value=NS(ref="new1"))
    monkeypatch.setattr(runner.board, "add_ticket", add)
    card = NS(project="Jarvis", ref="abc", title="Do a thing", url="u", employee="researcher")
    asyncio.run(r._file_handoffs(card, ["Fix the code in core/x.py"]))
    assert add.call_args.kwargs["employee"] == "builder"
    assert employees.pick("Research it", "research options", exclude="researcher") == "builder"


def test_pick_never_returns_the_excluded_employee_even_without_a_keyword_or_with_led_by():
    assert employees.pick("Do the thing", "nothing special", exclude="builder") not in ("builder", "")
    assert employees.pick("Do it", "led by the researcher", exclude="researcher") != "researcher"
    assert employees.pick("Do it", "led by the researcher") == "researcher"


def test_a_handoff_to_another_board_is_compared_with_that_boards_open_tickets(monkeypatch, tmp_path):
    r = _runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "HANDOFFS_FILED", tmp_path / "h.json")
    monkeypatch.setattr(runner.board, "boards", lambda: {"Jarvis": "local", "Other": "x"})
    seen = []

    async def tickets(project):
        seen.append(project)
        return [NS(title="Fix the retry in core/x.py", status="Todo", jarvis="Queued")] if project == "Jarvis" else []
    monkeypatch.setattr(runner.board, "all_tickets", tickets)
    add = AsyncMock(return_value=NS(ref="new1"))
    monkeypatch.setattr(runner.board, "add_ticket", add)
    card = NS(project="Other", ref="abc", title="Do a thing", url="u", employee="builder")
    asyncio.run(r._file_handoffs(card, ["In the Jarvis project, fix the retry in core/x.py"]))
    assert "Jarvis" in seen and add.call_count == 0


def test_a_handoff_naming_another_project_goes_to_its_board(monkeypatch, tmp_path):
    r = _runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "HANDOFFS_FILED", tmp_path / "h.json")
    add = AsyncMock(return_value=NS(ref="new1"))
    monkeypatch.setattr(runner.board, "add_ticket", add)
    monkeypatch.setattr(runner.board, "boards", lambda: {"Jarvis": "local", "Haydovchi darslari": "x"})
    monkeypatch.setattr(runner.board, "all_tickets", AsyncMock(return_value=[]))
    card = NS(project="Haydovchi darslari", ref="abc", title="Do a thing", url="u", employee="builder")
    asyncio.run(r._file_handoffs(card, ["In the Jarvis project, fix the retry in core/x.py"]))
    assert add.call_args.args[0] == "Jarvis"


def test_lane_dash_done_ticket_blocks_a_reworded_handoff_and_add_task(monkeypatch, tmp_path):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    done = NS(ref="d0ne0001", title="Add a lane-dash failure warning to report.md", status="Done", jarvis="Done", edited=now)
    new = "Say in the crash report when the lane-dash speed step failed"
    assert employees.repeats(new, [done.title])
    r = _runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "HANDOFFS_FILED", tmp_path / "h.json")
    monkeypatch.setattr(runner.board, "all_tickets", AsyncMock(return_value=[done]))
    add = AsyncMock(return_value=NS(ref="new1"))
    monkeypatch.setattr(runner.board, "add_ticket", add)
    asyncio.run(r._file_handoffs(CARD, [new]))
    assert add.call_count == 0

    from core import tools
    monkeypatch.setattr(tools.board, "boards", lambda: {"Jarvis": "x"})
    monkeypatch.setattr(tools, "project_stopped", lambda p: "")
    monkeypatch.setattr(tools.board, "all_tickets", AsyncMock(return_value=[done]))
    monkeypatch.setattr(tools.board, "add_ticket", add)
    fn = tools.make_server("Telegram")._tool_manager._tools["add_task"].fn
    kw = dict(project="Jarvis", task=new, request="Say it in the crash report", done_when="report says so")
    out = asyncio.run(fn(**kw))
    assert "d0ne0001" in out and "Not filed" in out and add.call_count == 0
    asyncio.run(fn(refile=True, **kw))
    assert add.call_count == 1


def test_add_task_refuses_when_the_named_report_already_has_follow_ups(monkeypatch):
    """Ticket 4c274c9e: the lead filed a fix for report a7f8b478 while its handoff tickets (worded differently) were open."""
    from core import tools
    fu = NS(ref="ff39bd54", title="In core/appserver.py ask(), re-read the chat", status="Todo", jarvis="Queued", prev="a7f8b478", edited="")
    gone = NS(ref="88e72d28", title="Prompt rule", status="Dropped", jarvis="-", prev="a7f8b478", edited="")
    other = NS(ref="0ther000", title="Something", status="Todo", jarvis="Queued", prev="", edited="")
    assert employees.follow_ups_of("Research ticket a7f8b478 found why", [fu, gone, other]) == [fu, gone]
    assert not employees.follow_ups_of("no ref here", [fu])
    two = NS(ref="22222222", title="Second", status="Todo", jarvis="Queued", prev="12345678, A7F8B478", edited="")
    assert employees.follow_ups_of("report a7f8b478", [two, other]) == [two]
    monkeypatch.setattr(tools.board, "boards", lambda: {"Jarvis": "x"})
    monkeypatch.setattr(tools, "project_stopped", lambda p: "")
    monkeypatch.setattr(tools.board, "all_tickets", AsyncMock(return_value=[fu, gone, other]))
    add = AsyncMock(return_value=NS(ref="new1"))
    monkeypatch.setattr(tools.board, "add_ticket", add)
    fn = tools.make_server("Telegram")._tool_manager._tools["add_task"].fn
    kw = dict(project="Jarvis", task="App chat: recheck replies", request="Fix what report a7f8b478 found in the chat",
              done_when="a test shows it")
    out = asyncio.run(fn(**kw))
    assert "ff39bd54" in out and "88e72d28" not in out and add.call_count == 0
    asyncio.run(fn(refile=True, **kw))
    assert add.call_count == 1


def test_handoff_host_comes_from_where_the_item_says_it_runs(monkeypatch):
    monkeypatch.setattr(runner.board, "HOSTS", ("mac", "satira"), raising=False)
    assert runner.board.named_host("On the Mac, redact the secrets in `var/logs/x.jsonl`.") == "mac"
    assert runner.board.named_host("On the Mac: scan the logs") == "mac"
    assert runner.board.named_host("On satira, restart Jarvis") == "satira"
    assert runner.board.named_host("On the other hand, fix it") == ""
    assert runner.board.named_host("Fix the crash on the Mac app") == ""


def test_a_handoff_for_the_mac_is_filed_pinned_to_the_mac(monkeypatch, tmp_path):
    r = _runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "HANDOFFS_FILED", tmp_path / "h.json")
    monkeypatch.setattr(runner.board, "all_tickets", AsyncMock(return_value=[]))
    add = AsyncMock(return_value=NS(ref="new1"))
    monkeypatch.setattr(runner.board, "add_ticket", add)
    asyncio.run(r._file_handoffs(CARD, ["On the Mac, run a scan of var/logs/*.jsonl and redact every .env value."]))
    assert add.call_args.kwargs["host"] == "mac"
