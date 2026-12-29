from core import workerview as wv


def test_loop_ticket_gets_plain_title_and_stage():
    t = "[BC Loop proof-60s-quality R3/5] Builder: fix R2 findings, Bring the 60 s blockchain children's story"
    assert wv.loop_stage(t) == {"phase": "Building", "round": 3, "rounds": 5}
    assert wv.plain_title(t, "Visualization") == "Fix R2 findings, Bring the 60 s blockchain children's story"


def test_critic_phase_and_repeated_project_name():
    assert wv.loop_stage("[BC Loop x R1/5] Critic: check it")["phase"] == "Reviewing"
    assert wv.plain_title("Jarvis: Tickets should show a summary", "Jarvis") == "Tickets should show a summary"
    assert wv.loop_stage("Jarvis: plain ticket") == {}


def test_long_titles_are_cut_at_a_word():
    t = wv.plain_title("word " * 60)
    assert len(t) <= 92 and t.endswith("…") and "wor…" not in t


def test_plain_steps():
    assert wv.plain_step("finishing up") == "Wrapping up and saving the result"
    assert wv.plain_step("editing Api.kt") == "Editing Api.kt"
    assert wv.plain_step("running: pytest -q") == "Running the tests"
    assert wv.plain_step("running: Build the APK") == "Build the APK"
    assert wv.plain_step("starting") == "Getting started"
    assert wv.plain_step("searching the code") == "Looking through the code"


def test_shouting_runs_are_lowercased_but_single_acronyms_stay():
    assert wv.plain_title("[BC Loop m R1/5] Builder: DESIGN IMAGES ONLY, no app code") == "Design images only, no app code"
    assert wv.plain_title("Fix the API timeout") == "Fix the API timeout"


def test_raw_commands_never_reach_the_line():
    raw = ["running: cd /tmp; TOK=$(ssh satira cat /etc/secret); curl -H \"Authorization: $TOK\" https://x",
           "running: cd /home/a/proj && ./gradlew assembleRelease", "running: git status", "running: ls -la /var/x",
           "running: python3 - <<'EOF'", "running: " + "a=b; " * 30]
    for r in raw:
        out = wv.plain_step(r)
        assert not any(c in out for c in "$;/=|&<>`"), out
    assert wv.plain_step(raw[0]) == "Working on another computer"
    assert wv.plain_step(raw[1]) == "Building the project"
    assert wv.plain_step("running: ") == "Running a command"


def test_narration_and_readable_log_lines(tmp_path):
    from core import runner
    assert wv.log_line("• running: for i in $(seq 1 5); do sleep 10; done") == "• Running a command"
    assert wv.log_line("• said: Checking the log.") == "• said: Checking the log."
    assert wv.note_text("said: Waiting for the build.") == "Waiting for the build."
    assert wv.note_text("running: git status") == "Working with git"
    assert "[secret]" in wv.say_text("key sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789")
    import json
    p = tmp_path / "P-abc123.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Reading the runner first."},
            {"type": "tool_use", "id": "1", "name": "Bash", "input": {"command": "for i in $(seq 1 9); do sleep 1; done"}}]}}]))
    out = runner.progress_text(p, running=True)
    assert "Reading the runner first." in out and "$(seq" not in out
