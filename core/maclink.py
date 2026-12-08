"""The Mac link (ticket 757ea014): Mac-only tools keep working while a server runs Jarvis.

Sanjar: Mac-only tasks stay on the Mac. When Namangan (or Andijon) runs Jarvis, mac_task, run_on_mac, lock_mac,
the Mac screenshot, the guard, the app's Mac screen and the tickets of Mac projects (iOS builds, the Instagram
poster) are still done on the Mac: the server sends them there instead of switching them off.

The Mac has no public address, so it dials out. While its Jarvis waits as a standby (cluster.wait_while_standby)
it long-polls every server's node agent for jobs (GET /mac/poll), does each one with the same code it uses when it
runs Jarvis itself (core/macjobs.py), and posts the answer back (POST /mac/result). The Jarvis on a server hands a
job to its own node agent (POST /mac/call on 127.0.0.1) and gets the answer on that same request.

    server Jarvis --/mac/call--> node agent (MacQueue) <--/mac/poll, /mac/result-- Mac Jarvis (standby)

Three parts: MacQueue (inside the node agent), call()/available() (Jarvis on a server), serve() (the Mac).
"""
import asyncio
import base64
import collections
import contextlib
import itertools
import logging
import os
import time
from pathlib import Path
from typing import Awaitable, Callable

from .config import IS_MAC
from .paths import under_tests

log = logging.getLogger("jarvis.maclink")

POLL_WAIT = 25            # seconds one poll waits for a job (well under Cloudflare's 100 s)
ONLINE_FOR = 75           # the Mac polled within this long: it's linked
LOST_AFTER = 20           # a job the Mac took but no longer lists this long after taking it was lost on the way
STATUS_TTL = 10           # available() asks the node agent at most this often
# Under pytest, never target the host's live node agent so server tests cannot control the real Mac.
# Tests with an in-process test agent (test_mac_link.py, test_mac_follow_dev.py) point LOCAL_AGENT at it.
LOCAL_AGENT = "" if under_tests() else f"http://127.0.0.1:{os.environ.get('JARVIS_NODE_PORT', '8780')}"


class MacQueue:
    """The node agent's side: jobs from this server's Jarvis wait here until the Mac polls for them."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.jobs: collections.deque[dict] = collections.deque()      # not yet taken by the Mac
        self.waiting: dict[str, asyncio.Future] = {}                   # job id -> the caller's answer
        self.taken: dict[str, float] = {}                              # job id -> when the Mac took it
        self.ops: dict[str, str] = {}                                  # job id -> op, for the logs
        self.arrived = asyncio.Event()
        self.last_poll = 0.0
        self.polling = 0
        self._ids = itertools.count(1)

    def online(self) -> bool:
        return self.polling > 0 or (self.last_poll and self.clock() - self.last_poll < ONLINE_FOR)

    def status(self) -> dict:
        age = round(self.clock() - self.last_poll, 1) if self.last_poll else None
        return {"ok": True, "online": bool(self.online()), "age": age, "queued": len(self.jobs),
                "running": sorted(self.ops[i] for i in self.taken if i in self.ops)}

    async def call(self, op: str, args: dict | None = None, timeout: float = 60) -> dict:
        """Give the Mac one job and wait for its answer: {"ok": True, ...} or {"ok": False, "error"}."""
        if not self.online():
            return {"ok": False, "error": "The Mac isn't connected (asleep, offline or Jarvis isn't running there)."}
        jid = f"{int(time.time())}-{next(self._ids)}"
        fut = asyncio.get_running_loop().create_future()
        self.waiting[jid], self.ops[jid] = fut, op
        self.jobs.append({"id": jid, "op": op, "args": args or {}})
        self.arrived.set()
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            return {"ok": False, "error": f"The Mac didn't finish {op} within {timeout:.0f} s."}
        finally:
            self.waiting.pop(jid, None)
            self.taken.pop(jid, None)
            self.ops.pop(jid, None)
            self.jobs = collections.deque(j for j in self.jobs if j["id"] != jid)

    def _fail_lost(self, have: set[str]) -> None:
        """The Mac lists the jobs it's still doing on every poll: one it took but doesn't list was lost on the way
        (the poll's answer never reached it, or it restarted), so its caller hears it now instead of waiting."""
        now = self.clock()
        for jid, at in list(self.taken.items()):
            if jid not in have and now - at > LOST_AFTER:
                self.taken.pop(jid, None)
                if (fut := self.waiting.get(jid)) and not fut.done():
                    fut.set_result({"ok": False, "error": "The Mac lost the job (connection dropped or it restarted)."})

    async def poll(self, have: set[str] | None = None, wait: float = POLL_WAIT) -> list[dict]:
        """The Mac asks for work: returns the jobs waiting, or [] after `wait` seconds."""
        self.polling += 1
        self.last_poll = self.clock()
        try:
            self._fail_lost(have or set())
            if not self.jobs:
                self.arrived.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.arrived.wait(), wait)
            out = []
            while self.jobs:
                job = self.jobs.popleft()
                if job["id"] in self.waiting:            # its caller still waits for it
                    self.taken[job["id"]] = self.clock()
                    out.append(job)
            return out
        finally:
            self.polling -= 1
            self.last_poll = self.clock()

    def result(self, jid: str, res: dict) -> bool:
        self.taken.pop(jid, None)
        fut = self.waiting.get(jid)
        if fut is None or fut.done():
            log.info("mac link: answer for %s came after its caller stopped waiting", jid)
            return False
        fut.set_result(res if isinstance(res, dict) else {"ok": False, "error": "bad answer from the Mac"})
        return True


# --- Jarvis on a server --------------------------------------------------------------------------

_status = {"at": 0.0, "online": False}


def _headers() -> dict[str, str]:
    from . import cluster
    return cluster.auth_headers()


async def available(fresh: bool = False) -> bool:
    """Is the Mac linked to this server right now? Never on the Mac itself (it does its jobs directly)."""
    if IS_MAC or not _headers() or not LOCAL_AGENT:
        return False
    if not fresh and time.monotonic() - _status["at"] < STATUS_TTL:
        return _status["online"]
    import httpx
    online = False
    with contextlib.suppress(Exception):
        async with httpx.AsyncClient() as client:
            r = await client.get(f"{LOCAL_AGENT}/mac/status", headers=_headers(), timeout=5)
            online = bool(r.status_code == 200 and r.json().get("online"))
    _status.update(at=time.monotonic(), online=online)
    return online


async def call(op: str, timeout: float = 60, **args) -> dict:
    """Have the Mac do one job; {"ok": True, ...its answer} or {"ok": False, "error"}. Never raises."""
    if not LOCAL_AGENT:
        return {"ok": False, "error": "The Mac isn't connected (maclink disabled)."}
    import httpx
    try:
        async with httpx.AsyncClient() as client:
            r = await client.post(f"{LOCAL_AGENT}/mac/call", json={"op": op, "args": args, "timeout": timeout},
                                  headers=_headers(), timeout=timeout + 15)
        res = r.json()
    except Exception as e:
        return {"ok": False, "error": f"The Mac link failed: {type(e).__name__}: {str(e)[:200]}"}
    if not res.get("ok") and "isn't connected" in str(res.get("error")):
        _status.update(at=time.monotonic(), online=False)
    return res


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def save_files(files: list[dict], folder: Path) -> list[Path]:
    """Files the Mac sent back ([{"name", "b64"}]) saved into `folder` here."""
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for f in files or []:
        name = Path(str(f.get("name") or "")).name
        if not name or name.startswith("."):
            continue
        p = folder / name
        p.write_bytes(base64.b64decode(f.get("b64") or ""))
        out.append(p)
    return out


# --- the Mac ------------------------------------------------------------------------------------

Handler = Callable[[dict], Awaitable[dict]]

IN_FLIGHT: set[str] = set()     # link jobs this Mac is doing right now (any server); the standby reloads only at 0


def jobs_in_flight() -> int:
    return len(IN_FLIGHT)


async def _do(handlers: dict[str, Handler], job: dict) -> dict:
    fn = handlers.get(job.get("op", ""))
    if fn is None:
        return {"ok": False, "error": f"The Mac doesn't know the job {job.get('op')!r} (older code there?)."}
    try:
        res = await fn(job.get("args") or {})
        return {"ok": True, **(res or {})}
    except Exception as e:
        log.exception("mac link job %s failed", job.get("op"))
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}


async def _serve_one(name: str, url: str, handlers: dict[str, Handler],
                     on_connect: Callable[[], Awaitable] | None = None) -> None:
    """Poll one server for jobs for as long as the Mac is a standby; each job runs on its own. on_connect runs (beside
    the polling) each time the link to this server comes up, e.g. to catch up on what was done while it was down."""
    import httpx
    running: dict[str, asyncio.Task] = {}
    side: set[asyncio.Task] = set()            # on_connect runs (not jobs: never listed to the server)
    backoff = 5.0
    connected = False

    async def run(client: httpx.AsyncClient, job: dict) -> None:
        key = f"{name}:{job['id']}"
        IN_FLIGHT.add(key)
        try:
            await _run(client, job)
        finally:
            IN_FLIGHT.discard(key)

    async def _run(client: httpx.AsyncClient, job: dict) -> None:
        res = await _do(handlers, job)
        for attempt in range(3):
            try:
                r = await client.post(f"{url}/mac/result", json={"id": job["id"], "result": res},
                                      headers=_headers(), timeout=120)
                r.raise_for_status()
                break
            except Exception as e:
                log.warning("mac link: answer for %s to %s failed (%s)", job.get("op"), name, type(e).__name__)
                await asyncio.sleep(3 * (attempt + 1))
        running.pop(job["id"], None)

    # Uvicorn's default timeout_keep_alive is 5s; expire idle pool sockets sooner so poll doesn't hit ReadError
    async with httpx.AsyncClient(limits=httpx.Limits(keepalive_expiry=4.0)) as client:
        try:
            while True:
                try:
                    r = await client.get(f"{url}/mac/poll", params={"have": ",".join(running), "wait": POLL_WAIT},
                                         headers=_headers(), timeout=POLL_WAIT + 20)
                    r.raise_for_status()
                    jobs = r.json().get("jobs") or []
                    if not connected:
                        log.info("mac link: connected to %s", name)
                        connected = True
                        if on_connect is not None:
                            task = asyncio.create_task(_connected(on_connect))
                            side.add(task)
                            task.add_done_callback(side.discard)
                    backoff = 5.0
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    if connected:
                        log.info("mac link: lost %s (%s)", name, type(e).__name__)
                        connected = False
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60.0)
                    continue
                for job in jobs:
                    log.info("mac link: %s asks for %s", name, job.get("op"))
                    running[job["id"]] = asyncio.create_task(run(client, job))
        finally:
            for t in [*running.values(), *side]:
                t.cancel()


async def _connected(on_connect: Callable[[], Awaitable]) -> None:
    try:
        await on_connect()
    except Exception:
        log.exception("mac link: the on-connect step failed")


async def serve(handlers: dict[str, Handler], on_connect: Callable[[], Awaitable] | None = None) -> None:
    """On the Mac: take jobs from every server until cancelled (the Mac takes over Jarvis, or stops)."""
    from . import cluster
    if not _headers():
        return
    servers = [(n, u) for n, u in cluster.node_urls().items() if n != "mac"]
    await asyncio.gather(*(_serve_one(n, u, handlers, on_connect) for n, u in servers))
