"""What the Mac does for a server's Jarvis through the Mac link (core/maclink.py, ticket 757ea014).

Each job runs the same code the Mac uses when it runs Jarvis itself, so a tool behaves the same wherever Jarvis
is: mac_task's worker, run_on_mac's snippet, the lock, the screenshot, the guard, Antigravity, the app's Mac
screen, Instagram's live numbers, and the node-agent requests that run a Mac project's ticket here.
"""
import asyncio
import sys
from pathlib import Path

from .config import HERE
from .maclink import Handler, b64

MAX_PHOTOS = 10


def _files(paths: list[Path]) -> list[dict]:
    return [{"name": p.name, "b64": b64(p.read_bytes())} for p in paths[:MAX_PHOTOS] if p.is_file()]


async def _rpc(method: str, path: str, payload: dict | None, timeout: float = 120) -> dict:
    """A node-agent request (/workers/..., /health) done here the way the servers' SSH fallback does it."""
    import json
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(HERE / "scripts" / "node_agent.py"), "--rpc", method, path, cwd=str(HERE),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(json.dumps(payload).encode() if payload is not None else b""),
                                          timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError(f"{method} {path} took over {timeout:.0f} s on the Mac")
    lines = out.decode(errors="replace").strip().splitlines()
    if proc.returncode or not lines:
        raise RuntimeError(f"{method} {path} failed on the Mac: {err.decode(errors='replace').strip()[-300:]}")
    return json.loads(lines[-1])


def handlers(mac, guard) -> dict[str, Handler]:
    """mac: this Mac's MacWorker; guard: its Guard (or None)."""
    from . import macremote, tools
    from .mac import run_quick

    async def ping(a):
        return {"node": "mac"}

    async def run(a):
        return {"text": await run_quick(str(a.get("script") or ""), str(a.get("language") or "shell"))}

    async def lock(a):
        from . import guard as guard_mod
        return {"locked": bool(await asyncio.to_thread(guard_mod.lock_screen))}

    async def screenshot(a):
        path = await tools.take_screenshot("")
        return {"files": _files([path])}

    async def open_editor(a):
        return {"text": await tools.open_in_editor(str(a.get("project") or ""), str(a.get("path") or ""))}

    async def mac_task(a):
        text, photos, question = await mac.run(str(a.get("task") or ""), str(a.get("words") or ""),
                                               str(a.get("chat") or ""))
        return {"text": text, "question": question, "files": _files(photos)}

    async def mac_progress(a):
        return {"text": mac.progress(), "current": mac.current}

    async def mac_stop(a):
        stopped = mac.stop()
        if a.get("forget"):
            mac.forget()
        return {"stopped": stopped}

    async def guard_job(a):
        if guard is None:
            return {"text": "The Mac guard isn't available on the Mac right now."}
        action = str(a.get("action") or "status").strip().lower()
        if action == "on":
            return {"text": guard.arm()}
        if action == "off":
            return {"text": guard.disarm()}
        if action == "test":
            return {"text": await guard.test()}
        return {"text": guard.status()}

    async def rpc(a):
        return {"result": await _rpc(str(a.get("method") or "GET"), str(a.get("path") or "/health"), a.get("payload"))}

    async def screen(a):
        jpeg, w, h = await macremote.screen(int(a.get("w") or 1280))
        return {"jpeg": b64(jpeg), "w": w, "h": h}

    async def frame(a):
        head, jpeg = await macremote.grab({"op": "shot", "w": a.get("w", 1024), "q": a.get("q", 0.5),
                                           "last": a.get("last", "")})
        return {"head": head, "jpeg": b64(jpeg) if jpeg else ""}

    async def mac_input(a):
        return {"error": await macremote.do_input(a.get("body") or {})}

    async def wake(a):
        await macremote.wake()
        return {}

    async def release(a):
        await macremote.inputs.request({"op": "up", "x": float(a.get("x") or 0), "y": float(a.get("y") or 0)})
        return {}

    async def windows(a):
        return {"windows": await macremote.windows()}

    async def livestats_one(a):
        from . import livestats
        return {"result": await livestats._one(a.get("acc") or {}, asyncio.Semaphore(1))}

    return {"ping": ping, "run": run, "lock": lock, "screenshot": screenshot, "open_editor": open_editor,
            "mac_task": mac_task, "mac_progress": mac_progress, "mac_stop": mac_stop, "guard": guard_job,
            "rpc": rpc, "screen": screen, "frame": frame, "input": mac_input, "wake": wake, "release": release, "windows": windows,
            "livestats_one": livestats_one}
