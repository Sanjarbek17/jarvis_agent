"""Upwork from Jarvis's chat: runs upwork_job/upwork_mcp/act.py, which holds the drafts and does the real calls.

The timers there send Sanjar each job (ref + the exact proposal) through Jarvis; his answer comes back here.
Only the node with the Upwork login has the state folder, so elsewhere this says so instead of guessing.
"""
import asyncio
import json
import sys
from pathlib import Path

from .config import DEV

ACT = DEV / "upwork_job" / "upwork_mcp" / "act.py"
STATE = Path.home() / ".local/state/upwork-mcp"
TIMEOUT = 900      # a send is two Upwork calls of up to 5 minutes each


async def run(action: str, ref: str = "", letter: str = "", bid: float = 0) -> str:
    if not ACT.exists() or not STATE.is_dir():
        return "Upwork isn't set up on the server Jarvis runs on right now (its login is on satira). Nothing was done."
    proc = await asyncio.create_subprocess_exec(sys.executable, str(ACT), stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    data = json.dumps({"action": action, "ref": ref, "letter": letter, "bid": bid}).encode()
    try:
        out, err = await asyncio.wait_for(proc.communicate(data), TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        return "UNCLEAR: it took too long. Tell him to look on Upwork before trying again."
    if proc.returncode or not out.strip():
        return f"UNCLEAR: it broke ({err.decode(errors='replace').strip()[-300:]}). Check Upwork before trying again."
    return out.decode().strip()
