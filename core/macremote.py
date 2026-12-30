"""Control the Mac from the phone app and the website (ticket 436ccc83): the screen as JPEG frames, and
mouse and keyboard through scripts/mac.py (the same tool the Mac worker uses, so the same permissions).

Whoever has this has the whole Mac, so appserver only serves it to a login session (not
even at home), and Sanjar gets a Telegram message whenever a session starts controlling it.

Fast path (ticket 18cf9c7b): `mac.py serve` helpers stay running (one for frames, one for input, so a frame
never holds up the mouse), and the WebSocket /api/mac/live streams frames as fast as the phone takes them
while mouse and keys come back on the same socket: no Python start per click, no request per frame.
"""
import asyncio
import collections
import contextlib
import json
import logging
import math
import re
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
PYTHON = HERE / ".venv" / "bin" / "python"
MAC = HERE / "scripts" / "mac.py"
FRAME_AGE = 0.4                        # a frame this fresh is reused: two screens polling is one capture
TEXT_MAX = 5000
IDLE_STOP = 120                         # a helper nobody used for this long exits (they hold ~60 MB each)
log = logging.getLogger("jarvis.macremote")
_KEY = re.compile(r"^((cmd|command|ctrl|control|alt|option|shift|fn)\+)*([a-z0-9]+|[=\-\]\['`;\\,./])$")

_frames: dict[int, tuple[float, bytes, int, int]] = {}    # width -> (when, jpeg, screen w, screen h)
_screen_lock = asyncio.Lock()
REMOTE_GRACE = 10                       # seconds after his last remote click/key that the guard still lets pass
_last_remote = {"at": 0.0}              # when Sanjar last sent input from the app / website
_input_lock = asyncio.Lock()


def _number(body: dict, name: str, low: float = 0, high: float = 20000) -> float:
    value = body.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"bad {name}")
    return value


def input_command(body: dict) -> tuple[list[str], str]:
    """A request from the phone -> mac.py's arguments and what goes to its stdin. ValueError if it's not valid."""
    action = body.get("action")
    if action in ("click", "move"):
        args = [action, str(_number(body, "x")), str(_number(body, "y"))]
        if action == "click":
            args += ["--right"] * bool(body.get("right") is True) + ["--double"] * bool(body.get("double") is True)
        return args, ""
    if action == "drag":
        return ["drag", *(str(_number(body, n)) for n in ("x1", "y1", "x2", "y2"))], ""
    if action == "scroll":
        where = [str(_number(body, "x")), str(_number(body, "y"))] if "x" in body or "y" in body else []
        return ["scroll", str(int(_number(body, "dy", -100, 100))), *where], ""
    if action == "type":
        text = body.get("text")
        if not isinstance(text, str) or not text or len(text) > TEXT_MAX:
            raise ValueError("bad text")
        return ["type", "-"], text                     # by stdin: a typed password must not show in `ps`
    if action == "focus":
        return ["focus", str(int(_number(body, "pid", 1, 4_000_000)))], ""
    if action == "space":
        sid = int(_number(body, "id", 0, 10_000_000)) if "id" in body else 0
        idx = int(_number(body, "index", 0, 100)) if "index" in body else 0
        if sid <= 0 and idx <= 0:
            raise ValueError("bad space")
        return ["space", str(sid), str(idx)], ""
    if action == "key":
        combo = body.get("key")
        if not isinstance(combo, str) or not _KEY.match(combo.lower()):
            raise ValueError("bad key")
        return ["key", combo.lower()], ""
    raise ValueError("unknown action")


async def _run(*cmd, stdin: str = "", timeout: float = 30) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(stdin.encode()), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 1, "It took too long."
    return proc.returncode or 0, out.decode(errors="replace").strip()


def input_op(body: dict) -> dict:
    """A request from the phone or website -> the helper's request. ValueError if it isn't valid.
    Besides input_command's actions: down / move / drag / up {x, y} for dragging with the mouse held."""
    action = body.get("action")
    if action in ("down", "up") or (action == "drag" and "x1" not in body):   # a whole drag at once has x1..y2
        return {"op": action, "x": _number(body, "x"), "y": _number(body, "y")}
    args, stdin = input_command(body)
    op = {"op": action}
    if action in ("click", "move"):
        op.update(x=float(args[1]), y=float(args[2]))
        if action == "click":
            op.update(right="--right" in args, double="--double" in args)
    elif action == "drag":                               # a whole drag at once (old clients)
        op = {"op": "dragline", "x1": float(args[1]), "y1": float(args[2]), "x2": float(args[3]), "y2": float(args[4])}
    elif action == "scroll":
        op.update(dy=int(args[1]), x=float(args[2]) if len(args) > 2 else None, y=float(args[3]) if len(args) > 3 else None)
    elif action == "type":
        op["text"] = stdin
    elif action == "key":
        op["key"] = args[1]
    elif action == "focus":                              # switch to a window (ticket 95256775)
        title = body.get("title")
        op.update(pid=int(args[1]), title=title[:300] if isinstance(title, str) else "")
    elif action == "space":                              # switch to a Desktop / Space (ticket 764b0470)
        op.update(id=int(args[1]), index=int(args[2]))
    return op


class Helper:
    """One `mac.py serve` process, started when needed and stopped when idle; one request at a time."""

    def __init__(self, name: str):
        self.name = name
        self.proc: asyncio.subprocess.Process | None = None
        self.lock = asyncio.Lock()
        self.used = 0.0
        self.reaper: asyncio.Task | None = None

    async def _start(self) -> None:
        self.proc = await asyncio.create_subprocess_exec(str(PYTHON), str(MAC), "serve", stdin=asyncio.subprocess.PIPE,
                                                         stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                                                         limit=8_000_000)
        if self.reaper is None or self.reaper.done():
            self.reaper = asyncio.create_task(self._reap())

    async def _reap(self) -> None:
        while self.proc and self.proc.returncode is None:
            await asyncio.sleep(15)
            if time.monotonic() - self.used > IDLE_STOP and not self.lock.locked():
                await self.stop()

    async def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc and proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.stdin.close()
                await asyncio.wait_for(proc.wait(), 3)
            if proc.returncode is None:
                proc.kill()

    async def request(self, req: dict, timeout: float = 20) -> tuple[dict, bytes]:
        async with self.lock:
            self.used = time.monotonic()
            for attempt in (1, 2):                        # a helper that died is started again once
                if self.proc is None or self.proc.returncode is not None:
                    await self._start()
                try:
                    self.proc.stdin.write(json.dumps(req).encode() + b"\n")
                    await self.proc.stdin.drain()
                    head = json.loads(await asyncio.wait_for(self.proc.stdout.readline(), timeout))
                    body = await asyncio.wait_for(self.proc.stdout.readexactly(head["len"]), timeout) if head.get("len") else b""
                    return head, body
                except (ConnectionError, asyncio.IncompleteReadError, json.JSONDecodeError, asyncio.TimeoutError) as e:
                    log.warning("mac helper %s: %r", self.name, e)
                    await self.stop()
                    if attempt == 2:
                        return {"ok": False, "error": "The Mac helper stopped. Try again."}, b""
        return {"ok": False, "error": "unreachable"}, b""


frames = Helper("frames")
inputs = Helper("input")
SHOT_TIMEOUT = 6           # a dark display makes the capture hang instead of failing (14 Nov: live view stayed black)


def display_asleep() -> bool:
    try:
        import Quartz
        return bool(Quartz.CGDisplayIsAsleep(Quartz.CGMainDisplayID()))
    except Exception:
        return False


async def grab(req: dict) -> tuple[dict, bytes]:
    """One frame from the frames helper. If the capture fails or hangs, the display is most likely dark: wake it
    (as the app's wake button does), start a fresh helper and try once more (ticket 40f533c4: the app showed
    nothing to control, so Sanjar was "locked out" of an unlocked Mac)."""
    if display_asleep():                                  # known at once: no waiting for a capture to hang
        log.info("mac remote: the display is asleep, waking it")
        await wake()
    head, jpeg = await frames.request(req, timeout=SHOT_TIMEOUT)
    if head.get("ok") and (jpeg or head.get("same")):
        return head, jpeg
    log.info("mac remote: no picture (%s), waking the display", head.get("error", "?")[:80])
    await wake()
    await frames.stop()
    return await frames.request(req, timeout=SHOT_TIMEOUT * 2)


def last_input_at() -> float:
    """When Sanjar last sent input (or a wake) from the app / website, epoch seconds."""
    return _last_remote["at"]


def controlling(grace: float = REMOTE_GRACE) -> bool:
    """Is Sanjar driving the Mac from the app right now? The guard must not lock it under him (ticket 70e8ad2f):
    his remote clicks and keys look exactly like someone at the keyboard. Only input counts: just watching the
    screen from the app leaves the guard on, so a real touch then still locks it."""
    return time.time() - _last_remote["at"] < grace


def _mark_remote() -> None:
    _last_remote["at"] = time.time()


async def do_input(body: dict) -> str:
    """Do it on the Mac; returns an error message, or "" if it worked."""
    op = input_op(body)
    _mark_remote()                                        # before: the guard polls while the click happens
    if op["op"] == "dragline":                            # down, 20 steps, up: as mac.py drag did
        steps = [{"op": "down", "x": op["x1"], "y": op["y1"]}]
        steps += [{"op": "drag", "x": op["x1"] + (op["x2"] - op["x1"]) * i / 20, "y": op["y1"] + (op["y2"] - op["y1"]) * i / 20}
                  for i in range(1, 21)]
        steps.append({"op": "up", "x": op["x2"], "y": op["y2"]})
    else:
        steps = [op]
    try:
        for step in steps:
            head, _ = await inputs.request(step, timeout=60 if op["op"] == "type" else 20)
            if not head.get("ok"):
                return head.get("error") or "It didn't work."
        return ""
    finally:
        _mark_remote()                                    # and after: typing a long text takes a while


async def windows() -> list[dict]:
    """The windows on the Mac's screen, to switch between (ticket 95256775)."""
    head, _ = await inputs.request({"op": "windows"})
    if not head.get("ok"):
        raise RuntimeError(head.get("error") or "Couldn't list the windows.")
    return head.get("windows") or []


async def spaces() -> list[dict]:
    """The Spaces (Desktops + fullscreen apps) on the Mac, to switch between (ticket 764b0470)."""
    head, _ = await inputs.request({"op": "spaces"})
    if not head.get("ok"):
        raise RuntimeError(head.get("error") or "Couldn't list the Spaces.")
    return head.get("spaces") or []


async def resume() -> None:
    """Sanjar opened the Mac's screen in the app: he may control it (again) after a touch of the Mac stopped him."""
    await inputs.request({"op": "resume"})


async def wake() -> None:
    """Wake the display (it's asleep when nobody's at the Mac and the picture is black)."""
    _mark_remote()                                        # "-u" counts as user activity: the guard would see a touch
    await _run("caffeinate", "-u", "-t", "2", timeout=5)
    _mark_remote()


async def screen(width: int = 1280) -> tuple[bytes, int, int]:
    """One frame as JPEG, `width` pixels wide, and the screen's size in points (for the old request-per-frame clients)."""
    width = max(480, min(int(width), 1920))
    async with _screen_lock:
        hit = _frames.get(width)
        if hit and time.monotonic() - hit[0] < FRAME_AGE:
            return hit[1], hit[2], hit[3]
        head, jpeg = await grab({"op": "shot", "w": width, "q": 0.6})
        if not head.get("ok") or not jpeg:
            raise RuntimeError(head.get("error") or "Screenshot failed: the display may be asleep.")
        _frames.clear()
        _frames[width] = (time.monotonic(), jpeg, head["w"], head["h"])
        return jpeg, head["w"], head["h"]


# --- the Mac through the Mac link (a server runs Jarvis; ticket 757ea014) ------------------------

class Linked:
    """The same calls as this module's local ones, done on the Mac through core/maclink.py."""

    @staticmethod
    async def _call(op: str, timeout: float = 30, **args) -> dict:
        from . import maclink
        res = await maclink.call(op, timeout=timeout, **args)
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "The Mac didn't answer.")
        return res

    async def grab(self, req: dict) -> tuple[dict, bytes]:
        import base64
        try:
            res = await self._call("frame", timeout=SHOT_TIMEOUT * 3, w=req.get("w"), q=req.get("q"), last=req.get("last", ""))
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}, b""
        return res.get("head") or {"ok": False, "error": "no picture"}, base64.b64decode(res.get("jpeg") or "")

    async def do_input(self, body: dict) -> str:
        input_op(body)                                   # a bad request fails here, as it does locally
        try:
            return (await self._call("input", timeout=90, body=body)).get("error") or ""
        except RuntimeError as e:
            return str(e)

    async def wake(self) -> None:
        with contextlib.suppress(RuntimeError):
            await self._call("wake")

    async def release(self, x: float, y: float) -> None:
        with contextlib.suppress(RuntimeError):
            await self._call("release", x=x, y=y)

    async def windows(self) -> list[dict]:
        return (await self._call("windows")).get("windows") or []

    async def spaces(self) -> list[dict]:
        return (await self._call("spaces")).get("spaces") or []

    async def screen(self, width: int = 1280) -> tuple[bytes, int, int]:
        import base64
        res = await self._call("screen", timeout=40, w=width)
        return base64.b64decode(res["jpeg"]), res["w"], res["h"]


class Local:
    """This Mac (looked up at call time, so tests can replace the module's functions)."""

    @staticmethod
    async def grab(req: dict) -> tuple[dict, bytes]:
        return await grab(req)

    @staticmethod
    async def do_input(body: dict) -> str:
        return await do_input(body)

    @staticmethod
    async def wake() -> None:
        await wake()
        await resume()

    @staticmethod
    async def screen(width: int = 1280) -> tuple[bytes, int, int]:
        return await screen(width)

    @staticmethod
    async def windows() -> list[dict]:
        return await windows()

    @staticmethod
    async def spaces() -> list[dict]:
        return await spaces()

    @staticmethod
    async def release(x: float, y: float) -> None:
        await inputs.request({"op": "up", "x": x, "y": y})


# --- the live socket ------------------------------------------------------------------------------

COALESCE = ("move", "drag")             # only the newest of a run of these matters
FAST, SLOW = 0.07, 0.2                  # seconds between frames: while he's using it / when nothing happens
BUSY_FOR = 3.0                          # "using it" = input in the last few seconds


def pack(meta: dict, jpeg: bytes) -> bytes:
    """A frame message: 4 bytes of JSON length, the JSON, then the JPEG."""
    head = json.dumps(meta).encode()
    return len(head).to_bytes(4, "big") + head + jpeg


async def live(ws, width: int = 1024, quality: float = 0.5, mac=None) -> None:
    """Stream frames to `ws` (only when the picture changed, at most 2 waiting for the phone) and do its input.
    Text messages from the phone: {"t": "ack"} after showing a frame, {"t": "size", "w", "q"} to change the
    picture, or an input {"action": ...} like POST /api/mac/input. Ends when the socket closes.
    mac: Local (default) or Linked() when a server runs Jarvis."""
    mac = mac or Local
    await mac.wake()                                          # he's here to use it: a dark display gives no picture
    credit = asyncio.Semaphore(2)
    waiting: collections.deque = collections.deque()   # inputs in order; a run of moves keeps only its newest
    arrived = asyncio.Event()
    state = {"w": max(480, min(width, 1920)), "q": max(0.2, min(quality, 0.9)), "busy": 0.0, "held": None}

    async def receive():
        while True:
            msg = json.loads(await ws.receive_text())
            if not isinstance(msg, dict):
                continue
            if msg.get("t") == "ack":
                credit.release()
                continue
            if msg.get("t") == "size":
                with contextlib.suppress(TypeError, ValueError):
                    state["w"] = max(480, min(int(msg["w"]), 1920))
                    state["q"] = max(0.2, min(float(msg.get("q", state["q"])), 0.9))
                continue
            state["busy"] = time.monotonic()
            if msg.get("action") == "windows":                # the list goes straight back, not through the input queue
                try:
                    await ws.send_text(json.dumps({"t": "windows", "windows": await mac.windows()}))
                except Exception as e:
                    await ws.send_text(json.dumps({"t": "error", "error": str(e)[:200]}))
                continue
            if msg.get("action") == "spaces":                 # Desktops / Spaces list goes straight back too
                try:
                    await ws.send_text(json.dumps({"t": "spaces", "spaces": await mac.spaces()}))
                except Exception as e:
                    await ws.send_text(json.dumps({"t": "error", "error": str(e)[:200]}))
                continue
            if msg.get("action") != "wake":
                try:
                    op = input_op(msg)
                except ValueError as e:
                    await ws.send_text(json.dumps({"t": "error", "error": str(e)}))
                    continue
                if op["op"] == "down":
                    state["held"] = (op["x"], op["y"])
                elif op["op"] in ("drag", "move") and state["held"]:
                    state["held"] = (op["x"], op["y"])
                elif op["op"] == "up":
                    state["held"] = None
            waiting.append(msg)          # done by work(), so acks never wait behind the mouse (ticket 439b8193)
            arrived.set()

    async def work():
        while True:
            await arrived.wait()
            arrived.clear()
            while waiting:
                msg = waiting.popleft()
                # moves that piled up on a slow connection: go straight to the newest, don't replay the trail
                while msg.get("action") in COALESCE and waiting and waiting[0].get("action") == msg["action"]:
                    msg = waiting.popleft()
                if msg.get("action") == "wake":
                    await mac.wake()
                    continue
                err = await mac.do_input(msg)
                if err:
                    await ws.send_text(json.dumps({"t": "error", "error": err}))

    async def send():
        last = ""
        while True:
            await credit.acquire()
            started = time.monotonic()
            head, jpeg = await mac.grab({"op": "shot", "w": state["w"], "q": state["q"], "last": last})
            if not head.get("ok"):
                await ws.send_text(json.dumps({"t": "error", "error": head.get("error", "no picture")}))
                credit.release()
                await asyncio.sleep(2)
                continue
            if head.get("same"):
                credit.release()                         # nothing sent, nothing to wait for
                await ws.send_text(json.dumps({"t": "cursor", "cx": head["cx"], "cy": head["cy"]}))
            else:
                last = head["hash"]
                await ws.send_bytes(pack({"w": head["w"], "h": head["h"], "cx": head["cx"], "cy": head["cy"]}, jpeg))
            gap = FAST if time.monotonic() - state["busy"] < BUSY_FOR else SLOW
            await asyncio.sleep(max(0.0, gap - (time.monotonic() - started)))

    tasks = [asyncio.create_task(receive()), asyncio.create_task(send()), asyncio.create_task(work())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(BaseException):
                await t
        if state["held"]:                                # never leave the button down when the phone goes away
            with contextlib.suppress(Exception):
                await mac.release(state["held"][0], state["held"][1])
