"""Mouse, keyboard and screen for the Mac worker (core/mac.py), so it can use any app.

    mac.py check                    are Accessibility and Screen Recording allowed?
    mac.py shot [file.png]          screenshot, scaled so its pixels = click coordinates
    mac.py click X Y [--right] [--double]
    mac.py move X Y
    mac.py drag X1 Y1 X2 Y2
    mac.py scroll DY [X Y]          DY > 0 scrolls up, < 0 down (lines)
    mac.py type "any text"          types it (any language, emoji too); "-" reads the text from stdin
    mac.py size                     the main display in points: "1280 800"
    mac.py serve                    stay running for remote control (core/macremote.py): one JSON request
                                    per stdin line, one JSON line back; a frame's JPEG bytes follow its line
    mac.py key cmd+shift+t          one key or a combo: cmd ctrl alt shift + a key name

Coordinates are screen points, top-left = 0,0, the same as the pixels of `shot`.
Sanjar's own touch of the mouse, trackpad or keyboard stops it at once and for good for this job (core/hands.py):
it then exits with 75 and says so. Never work around that.
Needs Accessibility (mouse/keys) and Screen Recording (shot) for the app that runs Jarvis.
"""
import ctypes
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import ApplicationServices as AS
import objc
import Quartz as Q
from Foundation import NSArray, NSMutableData

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core import hands  # noqa: E402
from core.paths import VAR  # noqa: E402

SHOTS = VAR / "shots"
# Every click and key this tool makes is Jarvis's, not a stranger at the Mac: the guard (core/guard.py) skips input
# right after this marker changes (ticket 733814dd: the reel poster's clicks locked the Mac twice on 13 Nov).
AUTOMATION = VAR / "state" / "automation_input"
_marked = [0.0]


def _mark() -> None:
    now = time.time()
    if now - _marked[0] < 0.5:
        return
    _marked[0] = now
    try:
        AUTOMATION.parent.mkdir(parents=True, exist_ok=True)
        AUTOMATION.write_text(str(now))
    except OSError:
        pass


_session = [""]                 # core/hands.py session of this process ("" = by its environment)
_held: dict = {"mods": [], "mouse": None}     # what our own events hold down: let go of when we're stopped
_posting = threading.RLock()


def _send(event) -> None:
    _mark()
    Q.CGEventPost(Q.kCGHIDEventTap, event)


def _post(event) -> None:
    """Every event goes through here: not one more once Sanjar has touched the Mac (hands.Refused)."""
    with _posting:
        hands.check(_session[0])
        _note_held(event)
        _send(event)


def _note_held(event) -> None:
    kind = Q.CGEventGetType(event)
    if kind in (Q.kCGEventLeftMouseDown, Q.kCGEventRightMouseDown, Q.kCGEventLeftMouseDragged):
        at = Q.CGEventGetLocation(event)
        _held["mouse"] = (kind, at.x, at.y)
    elif kind in (Q.kCGEventLeftMouseUp, Q.kCGEventRightMouseUp):
        _held["mouse"] = None
    elif kind in (Q.kCGEventKeyDown, Q.kCGEventKeyUp, Q.kCGEventFlagsChanged):
        code = Q.CGEventGetIntegerValueField(event, Q.kCGKeyboardEventKeycode)
        if code in MOD_KEYS.values():
            _held["mods"] = [c for c in _held["mods"] if c != code]
            if Q.CGEventGetFlags(event) & CODE_FLAGS[code]:
                _held["mods"].append(code)


def let_go() -> None:
    """Stopped half-way: release a key or button we still hold, or his next click would be a drag or a Cmd-click.
    Only releases, at the pointer's own place; nothing when nothing is held."""
    with _posting:
        mouse, mods = _held["mouse"], _held["mods"]
        _held.update(mouse=None, mods=[])
        if mouse:
            right = mouse[0] == Q.kCGEventRightMouseDown
            e = Q.CGEventCreateMouseEvent(None, Q.kCGEventRightMouseUp if right else Q.kCGEventLeftMouseUp,
                                          cursor(), Q.kCGMouseButtonRight if right else Q.kCGMouseButtonLeft)
            Q.CGEventSetFlags(e, 0)
            _send(e)
        for code in reversed(mods):
            e = Q.CGEventCreateKeyboardEvent(None, code, False)
            Q.CGEventSetFlags(e, 0)
            _send(e)

KEYS = {
    "return": 36, "enter": 36, "tab": 48, "space": 49, "delete": 51, "backspace": 51, "esc": 53,
    "escape": 53, "forwarddelete": 117, "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
    "left": 123, "right": 124, "down": 125, "up": 126, "volumeup": 72, "volumedown": 73, "mute": 74,
    **{f"f{i}": c for i, c in enumerate([122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111], 1)},
    **dict(zip("asdfhgzxcv", [0, 1, 2, 3, 4, 5, 6, 7, 8, 9])), "b": 11, "q": 12, "w": 13, "e": 14,
    "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25,
    "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "l": 37,
    "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "`": 50,
}
MODS = {"cmd": Q.kCGEventFlagMaskCommand, "command": Q.kCGEventFlagMaskCommand,
        "ctrl": Q.kCGEventFlagMaskControl, "control": Q.kCGEventFlagMaskControl,
        "alt": Q.kCGEventFlagMaskAlternate, "option": Q.kCGEventFlagMaskAlternate,
        "shift": Q.kCGEventFlagMaskShift, "fn": Q.kCGEventFlagMaskSecondaryFn}
# the modifier keys themselves, pressed and let go around a combo (ticket 59c7e073)
MOD_KEYS = {"cmd": 55, "command": 55, "shift": 56, "alt": 58, "option": 58, "ctrl": 59, "control": 59, "fn": 63}
CODE_FLAGS = {code: MODS[name] for name, code in MOD_KEYS.items()}
# Arrow and navigation keys natively carry NumericPad | SecondaryFn; stripping them makes Mission Control ignore ctrl+arrow.
NAV_KEYS = {115, 116, 119, 121, 123, 124, 125, 126}
NAV_FLAGS = Q.kCGEventFlagMaskNumericPad | Q.kCGEventFlagMaskSecondaryFn


def check() -> None:
    """Report both permissions; asking also adds Jarvis's app to the list in System Settings."""
    ax = AS.AXIsProcessTrustedWithOptions({AS.kAXTrustedCheckOptionPrompt: True})
    rec = Q.CGPreflightScreenCaptureAccess() or Q.CGRequestScreenCaptureAccess()
    print(f"Accessibility (mouse/keyboard): {'allowed' if ax else 'NOT allowed'}")
    print(f"Screen Recording (screenshots): {'allowed' if rec else 'NOT allowed'}")
    if not (ax and rec):
        print("Sanjar has to switch it on once at the Mac: System Settings > Privacy & Security > "
              "Accessibility / Screen Recording (the entry for Jarvis's Python or caffeinate).")
        sys.exit(1)


def shot(path: str = "") -> None:
    out = Path(path) if path else SHOTS / f"mac_{int(time.time() * 1000)}.png"
    with tempfile.NamedTemporaryFile(suffix=".png") as raw:
        if subprocess.run(["screencapture", "-x", "-C", raw.name]).returncode:
            sys.exit("Screenshot failed: Screen Recording is probably not allowed for Jarvis "
                     "(or the display is asleep). Run `mac.py check` and tell Sanjar.")
        bounds = Q.CGDisplayBounds(Q.CGMainDisplayID())
        # Retina screens capture at 2x; scale down so a pixel in the picture is a click point
        subprocess.run(["sips", "-z", str(int(bounds.size.height)), str(int(bounds.size.width)),
                        raw.name, "--out", str(out)], check=True, capture_output=True)
    print(f"{out} ({int(bounds.size.width)}x{int(bounds.size.height)} points)")


def _mouse(kind: int, x: float, y: float, button: int = Q.kCGMouseButtonLeft, clicks: int = 1) -> None:
    e = Q.CGEventCreateMouseEvent(None, kind, (x, y), button)
    Q.CGEventSetIntegerValueField(e, Q.kCGMouseEventClickState, clicks)
    # A plain click: no modifiers. A new event otherwise takes whatever macOS thinks is held right now, and a click
    # that carried Cmd turned a Dock click into "Show in Finder" (ticket 59c7e073).
    Q.CGEventSetFlags(e, 0)
    _post(e)


def click(x: float, y: float, right: bool = False, double: bool = False) -> None:
    down, up, button = ((Q.kCGEventRightMouseDown, Q.kCGEventRightMouseUp, Q.kCGMouseButtonRight) if right
                        else (Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseUp, Q.kCGMouseButtonLeft))
    _mouse(Q.kCGEventMouseMoved, x, y)
    time.sleep(0.05)
    for n in (1, 2) if double else (1,):
        _mouse(down, x, y, button, n)
        _mouse(up, x, y, button, n)
        time.sleep(0.05)


def drag(x1: float, y1: float, x2: float, y2: float) -> None:
    _mouse(Q.kCGEventMouseMoved, x1, y1)
    _mouse(Q.kCGEventLeftMouseDown, x1, y1)
    for i in range(1, 21):
        _mouse(Q.kCGEventLeftMouseDragged, x1 + (x2 - x1) * i / 20, y1 + (y2 - y1) * i / 20)
        time.sleep(0.01)
    _mouse(Q.kCGEventLeftMouseUp, x2, y2)


def scroll(dy: int, x: float | None = None, y: float | None = None) -> None:
    if x is not None:
        _mouse(Q.kCGEventMouseMoved, x, y)
    _post(Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitLine, 1, dy))


def type_text(text: str) -> None:
    for ch in text:
        if ch == "\n":
            key("return")
            continue
        for down in (True, False):
            e = Q.CGEventCreateKeyboardEvent(None, 0, down)
            Q.CGEventKeyboardSetUnicodeString(e, len(ch.encode("utf-16-le")) // 2, ch)
            # No modifiers on typed text. Without this the event takes the system's current modifier state, which a
            # key("cmd+v") just before leaves holding Cmd, so every "n" typed became Cmd+N (dozens of empty Chrome
            # windows, 2026-11-10 and 11-14, ticket 4445813a).
            Q.CGEventSetFlags(e, 0)
            _post(e)
        time.sleep(0.01)


def key(combo: str) -> None:
    *mods, name = combo.lower().split("+")
    if name not in KEYS:
        sys.exit(f"Unknown key {name!r}. Known: {', '.join(sorted(KEYS))}")
    for m in mods:
        if m not in MODS:
            sys.exit(f"Unknown modifier {m!r}. Known: {', '.join(sorted(MODS))}")
    for keycode, down, flags in combo_events(mods, KEYS[name]):
        e = Q.CGEventCreateKeyboardEvent(None, keycode, down)
        Q.CGEventSetFlags(e, flags)
        _post(e)
        time.sleep(0.01)


def combo_events(mods: list[str], keycode: int) -> list[tuple[int, bool, int]]:
    """A key combo as real fingers do it (ticket 59c7e073): each modifier key down, the key down and up, the
    modifiers up in reverse, every event with the modifiers held at that moment. macOS keeps the modifiers of the
    last event as "held"; sending only the key with Cmd set left Cmd held after every shortcut, so the next click
    was a Cmd-click (a Dock icon opened in Finder) and typed letters were shortcuts (4445813a)."""
    events, held = [], 0
    extra = NAV_FLAGS if keycode in NAV_KEYS else 0
    for m in mods:
        held |= MODS[m]
        events.append((MOD_KEYS[m], True, held))
    events += [(keycode, True, held | extra), (keycode, False, held | extra)]
    for m in reversed(mods):
        held &= ~MODS[m]
        events.append((MOD_KEYS[m], False, held))
    return events


# --- serve: a long-running helper, so remote control doesn't start Python for every click -------

def frame(width: int = 1024, quality: float = 0.5) -> tuple[bytes, int, int]:
    """The main display as JPEG `width` pixels wide, in memory (no screencapture, no files): ~60 ms."""
    image = Q.CGDisplayCreateImage(Q.CGMainDisplayID())
    if image is None:
        raise RuntimeError("no picture: Screen Recording is off, or the display is asleep")
    data = NSMutableData.data()
    dest = Q.CGImageDestinationCreateWithData(data, "public.jpeg", 1, None)
    Q.CGImageDestinationAddImage(dest, image, {Q.kCGImageDestinationLossyCompressionQuality: quality,
                                               Q.kCGImageDestinationImageMaxPixelSize: width})
    if not Q.CGImageDestinationFinalize(dest):
        raise RuntimeError("couldn't make the JPEG")
    bounds = Q.CGDisplayBounds(Q.CGMainDisplayID())
    return bytes(data), int(bounds.size.width), int(bounds.size.height)


def cursor() -> tuple[int, int]:
    at = Q.CGEventGetLocation(Q.CGEventCreate(None))
    return int(at.x), int(at.y)


def windows() -> list[dict]:
    """The windows on screen, front to back: [{pid, app, title}] (ticket 95256775). Titles need Screen Recording."""
    me = os.getpid()
    out = []
    for w in Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements, Q.kCGNullWindowID) or []:
        if w.get("kCGWindowLayer") != 0 or w.get("kCGWindowOwnerPID") == me:
            continue
        b = w.get("kCGWindowBounds") or {}
        if b.get("Width", 0) < 80 or b.get("Height", 0) < 60:        # menu-bar extras, tiny helpers
            continue
        out.append({"pid": int(w["kCGWindowOwnerPID"]), "app": str(w.get("kCGWindowOwnerName") or ""),
                    "title": str(w.get("kCGWindowName") or "")})
    return out


_CG_CACHE: tuple | None = None


def _cg():
    """CoreGraphics + CoreFoundation private Space functions (loaded once)."""
    global _CG_CACHE
    if _CG_CACHE is None:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cg.CGSMainConnectionID.restype = ctypes.c_uint32
        cg.CGSGetActiveSpace.argtypes = [ctypes.c_uint32]
        cg.CGSGetActiveSpace.restype = ctypes.c_uint64
        cg.CGSCopyManagedDisplaySpaces.argtypes = [ctypes.c_uint32]
        cg.CGSCopyManagedDisplaySpaces.restype = ctypes.c_void_p
        cg.CGSManagedDisplaySetCurrentSpace.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint64]
        cg.CGSManagedDisplaySetCurrentSpace.restype = ctypes.c_int
        cg.CGSCopySpacesForWindows.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        cg.CGSCopySpacesForWindows.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        _CG_CACHE = (cg, cf)
    return _CG_CACHE


def _main_display_entry(displays: list) -> dict:
    """Pick the main display's entry from CGSCopyManagedDisplaySpaces."""
    if not displays:
        return {}
    try:
        uuid_ref = Q.CGDisplayCreateUUIDFromDisplayID(Q.CGMainDisplayID())
        if uuid_ref is not None:
            main_uuid = str(Q.CFUUIDCreateString(None, uuid_ref)).upper()
            for d in displays:
                if str(d.get("Display Identifier") or "").upper() == main_uuid:
                    return d
    except Exception:
        pass
    return displays[0]


def _space_apps(cg, cid: int) -> dict[int, list[str]]:
    """Best-effort map of Space id -> distinct app names with normal windows on that Space."""
    by_space: dict[int, list[str]] = {}
    me = os.getpid()
    try:
        wins = Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionAll | Q.kCGWindowListExcludeDesktopElements, Q.kCGNullWindowID) or []
        for w in wins:
            if w.get("kCGWindowLayer") != 0 or w.get("kCGWindowOwnerPID") == me:
                continue
            b = w.get("kCGWindowBounds") or {}
            if b.get("Width", 0) < 80 or b.get("Height", 0) < 60:
                continue
            app = str(w.get("kCGWindowOwnerName") or "").strip()
            wid = int(w.get("kCGWindowNumber") or 0)
            if not app or wid <= 0:
                continue
            ptr = cg.CGSCopySpacesForWindows(cid, 0x7, objc.pyobjc_id(NSArray.arrayWithObject_(wid)))
            if not ptr:
                continue
            for sid in objc.objc_object(c_void_p=ptr):
                apps = by_space.setdefault(int(sid), [])
                if app not in apps:
                    apps.append(app)
    except Exception:
        pass
    return by_space


def _space_label(s: dict, desktop_num: int, apps: list[str]) -> str:
    """Human-readable label for a Desktop or fullscreen Space."""
    stype = int(s.get("type") or 0)
    if stype == 4:
        tiles = ((s.get("TileLayoutManager") or {}).get("TileSpaces")) or []
        parts = []
        for t in tiles:
            app = str(t.get("appName") or "").strip()
            title = str(t.get("name") or "").strip()
            if app and title and title != app:
                parts.append(f"{app}: {title}")
            elif app or title:
                parts.append(app or title)
        if parts:
            return " + ".join(parts)
    base = f"Desktop {desktop_num}"
    return f"{base}: {', '.join(apps[:3])}" if apps else base


def spaces() -> list[dict]:
    """Spaces (Desktops + fullscreen apps) on the main display, left to right (ticket 764b0470)."""
    cg, _ = _cg()
    cid = cg.CGSMainConnectionID()
    ptr = cg.CGSCopyManagedDisplaySpaces(cid)
    if not ptr:
        raise RuntimeError("Couldn't read the Mac's Spaces.")
    entry = _main_display_entry(list(objc.objc_object(c_void_p=ptr) or []))
    raw = list(entry.get("Spaces") or [])
    if not raw:
        raise RuntimeError("No Spaces found on the Mac.")
    current_id = int(((entry.get("Current Space") or {}).get("id64")) or cg.CGSGetActiveSpace(cid) or 0)
    apps_map = _space_apps(cg, cid)
    out = []
    desktop_num = 0
    for idx, s in enumerate(raw, 1):
        sid = int(s.get("id64") or 0)
        stype = int(s.get("type") or 0)
        if stype != 4:
            desktop_num += 1
        out.append({
            "id": sid,
            "index": idx,
            "name": _space_label(s, desktop_num, apps_map.get(sid, [])),
            "type": stype,
            "current": sid == current_id,
        })
    return out


def switch_space(space_id: int = 0, index: int = 0) -> None:
    """Switch to the requested Space (by id64 or 1-based index on the main display) (ticket 764b0470)."""
    cg, cf = _cg()
    cid = cg.CGSMainConnectionID()
    ptr = cg.CGSCopyManagedDisplaySpaces(cid)
    entry = _main_display_entry(list(objc.objc_object(c_void_p=ptr) or []))
    raw = list(entry.get("Spaces") or [])
    if not raw:
        raise RuntimeError("No Spaces found on the Mac.")
    ids = [int(s.get("id64") or 0) for s in raw]
    cur_id = int(((entry.get("Current Space") or {}).get("id64")) or cg.CGSGetActiveSpace(cid) or 0)
    cur_pos = ids.index(cur_id) if cur_id in ids else 0
    if space_id > 0 and space_id in ids:
        tgt_pos = ids.index(space_id)
    elif 1 <= index <= len(ids):
        tgt_pos = index - 1
    else:
        raise RuntimeError("That Space is no longer open.")
    delta = tgt_pos - cur_pos
    if delta == 0:
        return
    combo = "ctrl+right" if delta > 0 else "ctrl+left"
    for i in range(abs(delta)):
        key(combo)
        if i + 1 < abs(delta):
            time.sleep(0.35)
    time.sleep(0.4)
    if cg.CGSGetActiveSpace(cid) != ids[tgt_pos]:
        hands.check(_session[0])
        disp_id = str(entry.get("Display Identifier") or "")
        if disp_id:
            cf_disp = cf.CFStringCreateWithCString(None, disp_id.encode(), 0x08000100)
            cg.CGSManagedDisplaySetCurrentSpace(cid, cf_disp, ids[tgt_pos])


FOCUS_SCRIPT = """on run argv
    set thePid to (item 1 of argv) as integer
    set theTitle to item 2 of argv
    tell application "System Events"
        set p to first process whose unix id is thePid
        set frontmost of p to true
        if theTitle is not "" then
            try
                perform action "AXRaise" of (first window of p whose name is theTitle)
            end try
        end if
    end tell
end run"""


def focus(pid: int, title: str = "") -> None:
    """Bring that app's window to the front (the window with that title if it has one)."""
    hands.check(_session[0])
    done = subprocess.run(["/usr/bin/osascript", "-e", FOCUS_SCRIPT, str(int(pid)), title], capture_output=True, text=True, timeout=10)
    if done.returncode:
        raise RuntimeError(done.stderr.strip()[:200] or "Couldn't switch to that window.")


def handle(req: dict) -> tuple[dict, bytes]:
    """One request of `serve`. Input requests are already checked by core/macremote.py."""
    op = req.get("op")
    if op == "shot":
        jpeg, w, h = frame(int(req.get("w", 1024)), float(req.get("q", 0.5)))
        cx, cy = cursor()
        digest = hashlib.blake2b(jpeg, digest_size=8).hexdigest()
        if digest == req.get("last"):
            return {"ok": True, "same": True, "cx": cx, "cy": cy}, b""
        return {"ok": True, "len": len(jpeg), "w": w, "h": h, "cx": cx, "cy": cy, "hash": digest}, jpeg
    if op == "windows":
        return {"ok": True, "windows": windows()}, b""
    if op == "spaces":
        return {"ok": True, "spaces": spaces()}, b""
    if not AS.AXIsProcessTrusted():
        raise RuntimeError("Accessibility is off for Jarvis, so it can't use the mouse or keyboard.")
    if op == "resume":                      # Sanjar opened the Mac's screen in the app (again): a new session
        new_remote_session()
        return {"ok": True}, b""
    remote_may_control()
    if op == "focus":
        focus(req["pid"], req.get("title") or "")
        return {"ok": True}, b""
    if op == "space":
        switch_space(int(req.get("id") or 0), int(req.get("index") or 0))
        return {"ok": True}, b""
    x, y = req.get("x"), req.get("y")
    if op == "move":
        _mouse(Q.kCGEventMouseMoved, x, y)
    elif op == "down":
        _mouse(Q.kCGEventMouseMoved, x, y)
        _mouse(Q.kCGEventLeftMouseDown, x, y)
    elif op == "drag":
        _mouse(Q.kCGEventLeftMouseDragged, x, y)
    elif op == "up":
        _mouse(Q.kCGEventLeftMouseUp, x, y)
    elif op == "click":
        click(x, y, right=bool(req.get("right")), double=bool(req.get("double")))
    elif op == "scroll":
        scroll(int(req["dy"]), x, y)
    elif op == "type":
        type_text(req["text"])
    elif op == "key":
        name = req["key"].split("+")[-1]
        if name not in KEYS:
            raise RuntimeError(f"Unknown key {name!r}")
        key(req["key"])
    else:
        raise RuntimeError(f"unknown op {op!r}")
    return {"ok": True}, b""


REMOTE_BACK = 30          # seconds without a touch before his app may go on in the same view (older clients)


def new_remote_session() -> None:
    let_go()
    _session[0] = f"remote.{os.getpid()}-{time.time_ns() // 1_000_000:x}"


def remote_may_control() -> None:
    """Sanjar's own remote control stops at a touch too, until he opens the screen again or the Mac is left alone."""
    if not _session[0] or (hands.stopped(_session[0]) and not hands.in_use(REMOTE_BACK)):
        new_remote_session()
    try:
        if not (hands.DIR / "sessions" / _session[0] / "began").exists():
            hands.begin(_session[0], register=False)
        hands.check(_session[0])
    except hands.Refused:
        let_go()
        if hands.stopped(_session[0]):
            raise RuntimeError("Stopped: the Mac was touched. Open its screen again to go on controlling it.")
        raise


def _release_when_stopped() -> None:
    """A button held from the phone must not stay down when a touch stops the remote control."""
    while True:
        time.sleep(0.1)
        if (_held["mouse"] or _held["mods"]) and _session[0] and hands.stopped(_session[0]):
            let_go()


def serve() -> None:
    threading.Thread(target=_release_when_stopped, daemon=True).start()
    out = sys.stdout.buffer
    for line in sys.stdin.buffer:
        try:
            head, body = handle(json.loads(line))
        except Exception as e:                           # one bad request never ends the helper
            head, body = {"ok": False, "error": str(e)[:300]}, b""
        out.write(json.dumps(head).encode() + b"\n" + body)
        out.flush()


def main(args: list[str]) -> None:
    if not args:
        sys.exit(__doc__)
    cmd, rest = args[0], args[1:]
    nums = [float(a) for a in rest if not a.startswith("--")] if cmd in ("click", "move", "drag", "scroll") else []
    if cmd == "serve":
        serve()
        return
    if cmd == "size":
        bounds = Q.CGDisplayBounds(Q.CGMainDisplayID())
        print(int(bounds.size.width), int(bounds.size.height))
        return
    if cmd != "check" and cmd != "shot" and not AS.AXIsProcessTrusted():
        sys.exit("Accessibility is not allowed for Jarvis, so it can't use the mouse or keyboard. "
                 "Run `mac.py check` and tell Sanjar.")
    if cmd in ("click", "move", "drag", "scroll", "type", "key"):
        def ended(_sig, _frame):
            raise hands.Refused(hands.STOPPED_TEXT)
        signal.signal(signal.SIGTERM, ended)              # stopped by the watcher: let go of keys first
        try:
            hands.begin()
            act(cmd, rest, nums)
        except hands.Refused as e:
            let_go()
            print(e, file=sys.stderr)
            sys.exit(hands.EXIT)
    elif cmd == "check":
        check()
    elif cmd == "shot":
        shot(rest[0] if rest else "")
    else:
        sys.exit(__doc__)


def act(cmd: str, rest: list[str], nums: list[float]) -> None:
    if cmd == "click":
        click(*nums[:2], right="--right" in rest, double="--double" in rest)
    elif cmd == "move":
        _mouse(Q.kCGEventMouseMoved, *nums[:2])
    elif cmd == "drag":
        drag(*nums[:4])
    elif cmd == "scroll":
        scroll(int(nums[0]), *nums[1:3])
    elif cmd == "type":
        type_text(sys.stdin.read() if rest == ["-"] else " ".join(rest))
    elif cmd == "key":
        key(rest[0])


if __name__ == "__main__":
    main(sys.argv[1:])
