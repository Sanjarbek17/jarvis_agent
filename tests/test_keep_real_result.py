from core.runner import keep_real_result

REAL = "Pilot done.\n\n- ✅ Ollama installed\n- ✅ 20 requests ran\n" * 5


def test_short_followup_keeps_real_summary():
    out = keep_real_result(REAL, "The final summary above stands.")
    assert out.startswith(REAL.strip()) and out.endswith("The final summary above stands.")


def test_first_result_and_longer_new_result_win():
    assert keep_real_result("", "Done.") == "Done."
    assert keep_real_result("short", "A much longer new summary.") == "A much longer new summary."


def test_needs_me_stays_last():
    assert keep_real_result(REAL, "NEEDS ME: ok?").splitlines()[-1] == "NEEDS ME: ok?"
