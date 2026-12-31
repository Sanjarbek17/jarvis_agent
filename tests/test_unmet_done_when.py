from core.runner import NOT_DONE, unmet_done_when


def test_last_line_not_done_keeps_ticket_open():
    text = "Re-ran my tests, they pass.\n- ⚠️ no Tester comparison\n\nNOT DONE: side-by-side comparison with the videos"
    assert unmet_done_when(text) == "side-by-side comparison with the videos"


def test_finished_work_and_mid_text_mentions_are_not_blocked():
    assert unmet_done_when("All done.\n- ✅ tests pass") == ""
    assert unmet_done_when("NOT DONE: x\nThen I did it. All met.") == ""
    assert unmet_done_when("") == ""


def test_bare_marker_still_blocks():
    assert unmet_done_when(f"ok\n{NOT_DONE}") == "an item of its done_when"


def test_worker_prompt_tells_workers_to_check_done_when_once():
    from core import runner
    from core.board import Ticket
    for employee in ("", "builder"):
        t = Ticket(page_id="local:a", ref="a", project="Jarvis", title="t", status="", jarvis="", note="", sprint="",
                   url="", employee=employee)
        prompt = runner._worker_prompt(t, runner.SHOTS)
        assert NOT_DONE in prompt and "Done when" in prompt
        assert prompt.count("final check of the ticket") + prompt.count("ONE check of the real result") == 1


def test_hands_texts_start_with_the_marker():
    # core/hands/sessions.py runs under macOS's own python (no dotenv), so it can't import config: keep it in step here
    from core.hands import sessions
    assert sessions.BUSY_TEXT.startswith(NOT_DONE) and sessions.BLIND_TEXT.startswith(NOT_DONE)
