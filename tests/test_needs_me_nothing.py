import pytest
from core.runner import needs_me_question


@pytest.mark.parametrize("line", [
    "NEEDS ME: Nothing is waiting on Sanjar from this ticket.",
    "NEEDS ME: nothing",
    "NEEDS ME: none - all done",
    "NEEDS ME: No decision needed.",
    "NEEDS ME:",
])
def test_nothing_needed_is_not_a_question(line):
    assert needs_me_question(line) == ""


@pytest.mark.parametrize("line", [
    "NEEDS ME: merge dev into main?",
    "NEEDS ME: Which of the two logos do you want?",
    "NEEDS ME: nothing works until you send the API key, can you?",
])
def test_real_question_reaches_sanjar(line):
    assert needs_me_question(line) == line.split(":", 1)[1].strip()
