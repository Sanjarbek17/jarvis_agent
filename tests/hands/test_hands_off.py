"""Ticket 1f6f9959: Sanjar's own touch of the Mac stops everything that controls it, at once and for good. No test
here makes real input: events are caught before they're posted."""
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core import hands
from core.hands import Proc

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
REAL_SNAPSHOT = hands.snapshot              # conftest hides the real processes from every test
mac_only = pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS")


@pytest.fixture(autouse=True)
def place(tmp_path, monkeypatch):
    monkeypatch.setattr(hands.sessions, "DIR", tmp_path / "hands")
    monkeypatch.setattr(hands.sessions, "IS_MAC", True)
    monkeypatch.delenv("JARVIS_OWNER", raising=False)
    monkeypatch.setenv("JARVIS_HANDS", "abc12345.1")
    hands.watcher_says(True)                 # this process plays the watcher
    away(3600)


def away(seconds: float) -> None:
    hands.write_atomic(hands.DIR / "last_touch", "")
    at = time.time() - seconds
    os.utime(hands.DIR / "last_touch", (at, at))


# --- the rule itself

def test_a_touch_stops_every_session_that_controls_and_nothing_brings_it_back():
    hands.begin("abc12345.1")
    hands.begin("mac.2")
    hands.check("abc12345.1")
    assert sorted(hands.Watch().touch()) == ["abc12345.1", "mac.2"]
    for key in ("abc12345.1", "mac.2"):
        with pytest.raises(hands.Refused, match="Sanjar touched the Mac"):
            hands.check(key)
    away(9999)                               # he left long ago: still stopped
    with pytest.raises(hands.Refused, match="STOPPED"):
        hands.begin("abc12345.1")
    hands.begin("abc12345.77")               # a new worker process is a new job


def test_a_session_that_never_controlled_is_not_marked():
    (hands.DIR / "sessions" / "idle.1").mkdir(parents=True)
    assert hands.Watch().touch() == [] and not hands.stopped("idle.1")


def test_nothing_starts_while_he_uses_the_mac():
    away(20)
    with pytest.raises(hands.Refused, match="using the Mac"):
        hands.begin("abc12345.1")            # a ticket waits for a minute of quiet
    hands.begin("mac.1")                     # he asked for this one himself just now
    away(1)
    with pytest.raises(hands.Refused, match="using the Mac"):
        hands.begin("mac.2")
    hands.begin("run.1")


def test_no_watcher_means_no_control():
    hands.begin("abc12345.1")
    old = time.time() - 60
    os.utime(hands.DIR / "heartbeat", (old, old))
    with pytest.raises(hands.Refused, match="watcher"):
        hands.check("abc12345.1")
    with pytest.raises(hands.Refused, match="watcher"):
        hands.begin("abc12345.2")


def test_real_input_is_told_from_synthetic_by_its_source():
    import hands_watch as w
    assert w.is_real(1, 0) and w.is_real(10, 0) and w.is_real(22, 0) and w.is_real(5, 0, 0, 3)
    assert w.is_real(29, 0)                       # a trackpad gesture
    assert not w.is_real(1, 4242) and not w.is_real(10, 4242) and not w.is_real(5, 4242, 9, 9)   # a program's
    assert not w.is_real(5, 0, 0, 0)              # windows changed under a still pointer
    assert not w.is_real(13, 0) and not w.is_real(14, 0)


# --- finding the processes

def procs() -> dict:
    e = " JARVIS_OWNER=abc12345 JARVIS_HANDS=abc12345.1"
    P = lambda ppid, born, cmd: Proc(ppid, born, cmd.replace(e, ""), e if e in cmd else "")
    return {1: P(0, 1, "/sbin/launchd"), 50: P(1, 1, "/x/python /j/jarvis.py"),
            100: P(50, 1, "/Users/s/.local/bin/claude -p Ticket" + e), 110: P(100, 1, "/bin/zsh -c loop" + e),
            111: P(110, 1, "python grid.py" + e), 112: P(111, 1, "python mac.py key end" + e),
            120: P(100, 1, "/bin/zsh -c build" + e), 121: P(120, 1, "node build.js" + e),
            130: P(1, 1, "python detached.py" + e), 131: P(130, 1, "/usr/bin/osascript -e tell" + e),
            200: P(1, 1, "/bin/zsh"), 201: P(200, 1, "python mine.py"), 202: P(201, 1, "python mac.py click 1 2")}


def test_chain_is_the_command_not_the_worker_or_jarvis():
    p = procs()
    assert hands.chain(112, p) == [112, 111, 110]
    assert hands.chain(131, p) == [131, 130]           # detached: still known by its session
    assert hands.chain(202, p) == [202, 201]            # typed in a terminal: not his shell
    assert hands.session_of(112, p) == "abc12345.1" and hands.session_of(202, p) == ""


def test_chain_ends_where_another_session_starts():
    p = procs() | {140: Proc(110, 1, "python inner.py", " JARVIS_HANDS=other.1"), 141: Proc(140, 1, "python mac.py key a", " JARVIS_HANDS=other.1")}
    assert hands.chain(141, p) == [141, 140]            # this file's own first run killed its test runner without it


@mac_only
def test_a_command_that_only_mentions_a_session_isnt_in_it(real_processes, children):
    code = "import time;time.sleep(30)"
    talk = subprocess.Popen([sys.executable, "-c", code, "JARVIS_HANDS=fake.1"], env={**os.environ, "JARVIS_HANDS": "true.1"})
    children.append(talk)
    time.sleep(0.3)
    assert hands.session_of(talk.pid, hands.snapshot()) == "true.1"


def test_control_dies_and_background_work_lives():
    p = procs()
    hands.register("abc12345.1", 111, 1.0)
    assert set(hands.control_pids("abc12345.1", p)) == {111, 112, 131, 130}
    hands.register("abc12345.1", 121, 999.0)           # an old pid that is another process now
    assert 121 not in hands.control_pids("abc12345.1", p)


def test_a_program_posting_its_own_events_is_adopted_and_stopped(monkeypatch):
    killed = []
    monkeypatch.setattr(hands.procs, "kill_control", killed.append)
    away(1)
    hands.Watch().adopt(121, procs())                    # its own CGEventPost while he's working
    assert hands.stopped("abc12345.1") == "touch" and killed == ["abc12345.1"]
    hands.Watch().adopt(202, procs())                    # not Jarvis's: his own tool
    assert hands.all_sessions() == ["abc12345.1"]


def test_visible_automated_browser_yes_his_chrome_and_headless_no():
    c = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    b = lambda s: hands.visible_browser(Proc(1, 1, s))
    assert b(c + " --remote-debugging-pipe --user-data-dir=/tmp/x")
    assert not b(c + " --headless=new --remote-debugging-pipe")
    assert not b(c) and not b(c + " --profile-directory=Profile 2 JARVIS_HANDS=x.1")
    assert not b(c + " --type=renderer --remote-debugging-port=1")


# --- with real processes

LOOP = """
import sys, time
sys.path.insert(0, {root!r})
from pathlib import Path
from core import hands
hands.DIR = Path({dir!r})
hands.begin()
n = 0
while True:
    try: hands.check()
    except hands.Refused: time.sleep(60)      # a script that ignores the refusal
    n += 1
    Path({out!r}).write_text(f"{{time.time()}} {{n}}")
    time.sleep(0.01)
"""


def start_loop(tmp_path, key="abc12345.1", detached=False):
    out = tmp_path / f"last-{key}"
    code = LOOP.format(root=str(ROOT), dir=str(hands.DIR), out=str(out))
    p = subprocess.Popen([sys.executable, "-c", code], env={**os.environ, "JARVIS_HANDS": key}, start_new_session=detached)
    end = time.time() + 15
    while not out.exists() and time.time() < end:
        time.sleep(0.02)
    assert out.exists()
    return p, out


@pytest.fixture
def real_processes(monkeypatch):
    monkeypatch.setattr(hands.procs, "snapshot", REAL_SNAPSHOT)


@pytest.fixture
def children():
    made = []
    yield made
    for p in made:
        p.kill()
        p.wait()


@mac_only
def test_touch_stops_and_kills_a_running_controller_under_a_second(real_processes, tmp_path, children):
    p, out = start_loop(tmp_path)
    children.append(p)
    bystander = subprocess.Popen(["sleep", "30"], env={**os.environ})
    children.append(bystander)
    t = time.time()
    hands.Watch().touch()
    assert p.wait(timeout=3) < 0 and time.time() - t < 1
    last = float(out.read_text().split()[0])
    assert last - t < 0.1                    # not one more action after the touch
    assert bystander.poll() is None          # background work that never controlled goes on


@mac_only
def test_stopping_the_ticket_kills_detached_control_too(real_processes, tmp_path, children):
    p, _ = start_loop(tmp_path, detached=True)
    other, _ = start_loop(tmp_path, key="ffff0000.1", detached=True)
    children += [p, other]
    hands.stop_owner("abc12345")
    assert p.wait(timeout=3) < 0 and other.poll() is None
    assert hands.stopped("abc12345.1") == "ended" and not hands.stopped("ffff0000.1")
    with pytest.raises(hands.Refused):
        hands.begin("abc12345.1")


@mac_only
def test_stopping_a_worker_reaches_commands_in_their_own_group(real_processes, tmp_path):
    from core import runner
    pidfile = tmp_path / "pid"
    code = ("import subprocess,time;from pathlib import Path;"
            f"p=subprocess.Popen(['sleep','60'],start_new_session=True);Path({str(pidfile)!r}).write_text(str(p.pid));time.sleep(60)")
    w = subprocess.Popen([sys.executable, "-c", code], start_new_session=True, env={**os.environ, "JARVIS_HANDS": "eeee1111.1"})
    end = time.time() + 10
    while not (pidfile.exists() and pidfile.read_text()) and time.time() < end:
        time.sleep(0.02)
    child = int(pidfile.read_text())
    runner.WorkerProc(w.pid).terminate()
    w.wait(timeout=5)
    end = time.time() + 3
    while time.time() < end and subprocess.run(["ps", "-p", str(child)], capture_output=True).returncode == 0:
        time.sleep(0.05)
    assert subprocess.run(["ps", "-p", str(child)], capture_output=True).returncode != 0


# --- each door

@mac_only
def test_mac_py_posts_nothing_more_after_a_touch_and_lets_go(monkeypatch):
    import Quartz as Q
    import mac
    sent = []

    def send(e):
        sent.append((Q.CGEventGetType(e), Q.CGEventGetIntegerValueField(e, Q.kCGKeyboardEventKeycode)))
        if len(sent) == 2:                       # Cmd and Shift are down: now he touches the trackpad
            hands.stop_session("abc12345.1")
    monkeypatch.setattr(mac, "_send", send)
    hands.begin("abc12345.1")
    with pytest.raises(hands.Refused):
        mac.key("cmd+shift+t")
    mac.let_go()
    assert [c for _, c in sent] == [55, 56, 56, 55]        # never the T; both keys released, last first
    sent.clear()
    for act in (lambda: mac.click(1, 1), lambda: mac.scroll(-5), lambda: mac.type_text("hi"), lambda: mac.drag(1, 1, 2, 2),
                lambda: mac.focus(1)):
        with pytest.raises(hands.Refused):
            act()
    assert sent == []


@mac_only
def test_mac_py_releases_a_held_mouse_button(monkeypatch):
    import Quartz as Q
    import mac
    sent = []
    monkeypatch.setattr(mac, "_send", lambda e: sent.append(Q.CGEventGetType(e)))
    hands.begin("abc12345.1")
    mac._mouse(Q.kCGEventLeftMouseDown, 5, 5)
    mac.let_go()
    mac.let_go()
    assert sent == [Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseUp]


@mac_only
def test_his_remote_control_stops_too_until_he_opens_the_screen_again(monkeypatch):
    import mac
    monkeypatch.setattr(mac, "_send", lambda e: None)
    monkeypatch.setattr(mac.AS, "AXIsProcessTrusted", lambda: True)
    monkeypatch.setattr(mac, "_session", [""])
    assert mac.handle({"op": "move", "x": 1, "y": 1})[0]["ok"]
    hands.Watch().touch()
    with pytest.raises(RuntimeError, match="was touched"):
        mac.handle({"op": "click", "x": 1, "y": 1})
    assert mac.handle({"op": "resume"})[0]["ok"] and mac.handle({"op": "move", "x": 1, "y": 1})[0]["ok"]


def test_real_chrome_opens_nothing_and_closes_nothing_under_his_hands(monkeypatch):
    import real_chrome
    ran = []
    monkeypatch.setattr(real_chrome.subprocess, "run", lambda *a, **k: ran.append(a))
    monkeypatch.setattr(real_chrome, "_load", lambda: [{"url": "u", "window": 1, "owner": "abc12345", "at": 0}])
    away(5)
    with pytest.raises(hands.Refused):
        real_chrome.open_page("https://x.uz")
    assert real_chrome.close("abc12345") == 0 and ran == []


def test_plain_osascript_and_open_ask_first():
    import hands_exec as h
    front = ["-e", 'tell application "Google Chrome" to activate']
    assert h.plan("osascript", front) == front and (hands.DIR / "sessions/abc12345.1/began").exists()
    assert h.plan("open", ["-a", "Simulator"]) == ["-a", "Simulator"]
    away(5)
    assert h.plan("open", ["-a", "Simulator"]) == ["-g", "-a", "Simulator"]      # may start, not jump in front
    hands.Watch().touch()
    for name, args in (("osascript", front), ("osascript", []), ("open", ["-a", "Simulator"])):
        with pytest.raises(hands.Refused):
            h.plan(name, args)
    volume = ["-e", "set volume output volume 20"]
    assert h.plan("osascript", volume) == volume           # touches no window: goes on


@mac_only
def test_the_wrapper_is_what_a_worker_runs(monkeypatch):
    monkeypatch.setattr(hands.watch, "_start_watcher", lambda: None)
    e = hands.env("abc12345", {**os.environ})
    assert e["PATH"].split(":")[0] == str(hands.BIN) and e["JARVIS_HANDS"].startswith("abc12345.")
    assert hands.env("x", e)["PATH"].count(str(hands.BIN)) == 1
    state = Path(e["JARVIS_VAR"]) / "state" / "hands" / "sessions" / e["JARVIS_HANDS"]
    state.mkdir(parents=True)
    (state / "stopped").write_text(json.dumps({"why": "touch"}))
    r = subprocess.run(["osascript", "-e", 'tell application "Finder" to activate'], env=e, capture_output=True, text=True, timeout=30)
    assert r.returncode == hands.EXIT and "Sanjar touched the Mac" in r.stderr


def test_a_mac_task_ends_and_says_why(monkeypatch, tmp_path):
    from core import mac
    monkeypatch.setattr(mac, "WORKDIR", tmp_path)
    monkeypatch.setattr(mac, "LOGS", tmp_path)
    monkeypatch.setattr(mac, "SHOTS", tmp_path)
    monkeypatch.setattr(mac, "SESSION", tmp_path / "s.json")
    monkeypatch.setattr(mac.accounts, "active_engine", lambda *a: "claude")
    real = asyncio.create_subprocess_exec

    async def fake(*cmd, **kw):
        return await real("/bin/sleep", "30", **kw)
    monkeypatch.setattr(mac.asyncio, "create_subprocess_exec", fake)

    async def go():
        w = mac.MacWorker()
        job = asyncio.create_task(w.run("open it", "open it"))
        while not w.hands:
            await asyncio.sleep(0.02)
        hands.stop_session(w.hands, "touch")
        return await asyncio.wait_for(job, 5)
    text, _, question = asyncio.run(go())
    assert text == mac.TOUCHED and not question


def test_hook_blocks_the_way_around_and_tells_a_stopped_worker_once():
    hook = ROOT / "scripts/hooks/no_raw_chrome.py"

    def run(cmd):
        return subprocess.run([sys.executable, str(hook)], input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}}),
                              capture_output=True, text=True, env={**os.environ, "JARVIS_HANDS": "hooked.1"})
    assert run("cd x; /usr/bin/osascript -e 'beep'").returncode == 2
    assert run("timeout 20 /usr/bin/open -a Notes").returncode == 2
    assert run("grep -rn /usr/bin/osascript core").returncode == 0
    d = Path(os.environ["JARVIS_VAR"]) / "state/hands/sessions/hooked.1"
    d.mkdir(parents=True, exist_ok=True)
    (d / "stopped").write_text(json.dumps({"why": "touch"}))
    first = run("ls")
    assert first.returncode == 2 and "Sanjar touched the Mac" in first.stderr
    assert run("ls").returncode == 0


def test_watcher_leaves_when_nobody_needs_it(monkeypatch):
    monkeypatch.setattr(hands.procs, "snapshot", lambda: {1: Proc(0, 1, "/sbin/launchd")})
    w = hands.Watch()
    assert w.tidy()
    w.needed_at -= 2 * w.ACTIVE_FOR
    assert not w.tidy()
    monkeypatch.setattr(hands.procs, "snapshot", procs)            # a worker lives
    assert w.tidy()
