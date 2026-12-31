from pathlib import Path

from core.runner import NOT_DONE, _worker_prompt, unmet_done_when


def test_last_line_not_done_keeps_ticket_open():
    text = "Re-ran my tests, they pass.\n- ⚠️ no Tester comparison\n\nNOT DONE: side-by-side comparison with the videos"
    assert unmet_done_when(text) == "side-by-side comparison with the videos"


def test_finished_work_and_mid_text_mentions_are_not_blocked():
    assert unmet_done_when("All done.\n- ✅ tests pass") == ""
    assert unmet_done_when("NOT DONE: x\nThen I did it. All met.") == ""
    assert unmet_done_when("") == ""


def test_bare_marker_still_blocks():
    assert unmet_done_when(f"ok\n{NOT_DONE}") == "an item of its done_when"


def test_worker_prompt_tells_workers_to_check_done_when():
    class T:
        pass
    import inspect
    src = inspect.getsource(_worker_prompt)
    assert "{NOT_DONE}" in src and "Done when" in src
