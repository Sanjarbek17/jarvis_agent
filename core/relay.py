"""Hand a script's request to the node that runs Jarvis right now (ticket 757ea014).

Root cause it fixes: scripts talk to "the running Jarvis" through files on their own machine (the outbox for
messages and files, boards.db for tickets, asks.json for requests to Sanjar). That only works on the node that runs
Jarvis. On a standby node the same calls went nowhere or into a copy the next state sync overwrites: on the Mac
waiting as a standby, send_file.py waited for a Jarvis that has no Telegram connection, and a Mac worker's
`board.py add` changed only the Mac's copy of the board. Now, when this node isn't the one running Jarvis, the
request goes to the node agent of the server that is (POST /relay/...), which does it there.

Only the standard library and core.paths: scripts outside Jarvis (the reel poster) import core.outbox cheaply.
"""
import json
import os
import socket
import sys
import time
import urllib.request
from pathlib import Path

from .paths import ROOT, VAR

HERE = Path(__file__).resolve().parent.parent
STANDBY = VAR / "state" / "cluster_standby"     # cluster.wait_while_standby(): the Mac's Jarvis waits as a standby
STANDBY_FRESH = 120
USER_AGENT = "jarvis-relay/1"
NO_RELAY = "JARVIS_NO_RELAY"                    # set by the node agent for what it runs: never relay twice
DEFAULT_URLS = {"andijon": "https://node-andijon.sanjarbek17.uz", "namangan": "https://node-namangan.sanjarbek17.uz"}


def _env() -> dict[str, str]:
    """Jarvis's settings: the process environment, else Jarvis's own .env (scripts of other projects have none)."""
    env: dict[str, str] = {}
    try:
        for line in (ROOT / ".env").read_text().splitlines():
            k, sep, v = line.strip().partition("=")
            if sep and k and not k.startswith("#"):
                env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    env.update(os.environ)
    return env


def node_name(env: dict[str, str] | None = None) -> str:
    env = env if env is not None else _env()
    return (env.get("JARVIS_NODE_NAME", "").strip().lower()
            or ("mac" if sys.platform == "darwin" else socket.gethostname().split(".")[0].split("-")[0].lower()))


NODES_FILE = HERE / "config" / "nodes.json"


def server_urls(env: dict[str, str] | None = None) -> dict[str, str]:
    env = env if env is not None else _env()
    urls = dict(DEFAULT_URLS)
    if not ("pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ) or NODES_FILE != HERE / "config" / "nodes.json":
        try:
            nodes = json.loads(NODES_FILE.read_text())
            if isinstance(nodes, dict):
                for k, v in nodes.items():
                    name = str(k).strip().lower()
                    if not isinstance(v, dict) or not name:
                        continue
                    if not v.get("enabled", True):
                        urls.pop(name, None)
                    elif u := str(v.get("url") or "").strip():
                        urls[name] = u.rstrip("/")
        except (OSError, ValueError, TypeError):
            pass
    for name in list(urls) + ["andijon", "namangan"]:
        if u := env.get(f"JARVIS_{name.upper()}_URL", "").strip():
            urls[name] = u.rstrip("/")
    if raw := env.get("JARVIS_NODE_URLS", "").strip():
        try:
            for k, v in json.loads(raw).items():
                if v:
                    urls[k.lower()] = str(v).rstrip("/")
        except (ValueError, AttributeError):
            pass
    return urls


def standby_here(now: float | None = None) -> bool:
    """The Mac's Jarvis is waiting as a standby (it holds the single-instance lock but runs nothing)."""
    try:
        data = json.loads(STANDBY.read_text())
        os.kill(int(data.get("pid") or 0), 0)
    except (OSError, ValueError, TypeError):
        return False
    return (now or time.time()) - float(data.get("at") or 0) < STANDBY_FRESH


def runs_jarvis_here() -> bool:
    from . import outbox
    return outbox.jarvis_running() and not standby_here()


def _request(url: str, token: str, data: dict | None = None, timeout: float = 8) -> dict:
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                                          # Cloudflare in front of the node agents refuses urllib's own
                                          # "Python-urllib/3.x" agent (error 1010, a 403), so every relay failed
                                          # and scripts on the Mac fell back to its stale copies (ticket 14b8850d)
                                          "User-Agent": USER_AGENT},
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or "{}")


_cache = {"at": 0.0, "url": ""}


def configured() -> bool:
    """This node is part of the cluster (has the token) and isn't told to skip relaying."""
    env = _env()
    return bool(env.get("JARVIS_CLUSTER_TOKEN", "").strip()) and not env.get(NO_RELAY)


def target_retrying(tries: int = 4, pause: float = 5) -> str:
    """target(), asked again a few times: one node agent restarting (they reload new code by themselves) or a
    slow Cloudflare answer must not look like "no node runs Jarvis" (ticket 7c8f49c4)."""
    for i in range(max(1, tries)):
        if url := target():
            return url
        if runs_jarvis_here() or not configured() or i == tries - 1:
            break
        time.sleep(pause)
    return ""


def target() -> str:
    """The node agent URL of the server running Jarvis when that isn't this node; "" = do it here (this node runs
    Jarvis, or no server does, e.g. the Mac runs it and can't be reached: then the old local way is all there is)."""
    env = _env()
    token = env.get("JARVIS_CLUSTER_TOKEN", "").strip()
    if not token or env.get(NO_RELAY) or runs_jarvis_here():
        return ""
    if time.monotonic() - _cache["at"] < 30:
        return _cache["url"]
    found, me = "", node_name(env)
    urls = server_urls(env)
    primary = env.get("JARVIS_PRIMARY", "").strip().lower() or "namangan"
    ordered = sorted(urls.items(), key=lambda kv: 0 if kv[0] == primary else 1)
    for name, url in ordered:
        if name == me:
            continue
        try:
            if _request(f"{url}/cluster/status", token, timeout=6).get("jarvis_running"):
                found = url
                break
        except Exception:
            continue
    if found:                                   # a miss is never remembered: it may be a node agent mid-restart
        _cache.update(at=time.monotonic(), url=found)
    return found


def post(url: str, path: str, data: dict, timeout: float = 60) -> dict:
    token = _env().get("JARVIS_CLUSTER_TOKEN", "").strip()
    try:
        return _request(f"{url}{path}", token, data, timeout=timeout)
    except Exception as e:
        return {"ok": False, "error": f"couldn't reach the node running Jarvis ({type(e).__name__}: {str(e)[:200]})"}
