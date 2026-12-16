"""Mint independent Telethon .session files for Andijon and Namangan and copy them over SSH.

Uses the running Mac Jarvis outbox (AcceptLoginTokenRequest) + TG_2FA_PASSWORD from .env
so standby hosts get separate Telegram auth keys and never conflict with Mac's var/jarvis.session.

Usage:
    .venv/bin/python scripts/mint_node_sessions.py
"""
import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import PasswordHashInvalidError, SessionPasswordNeededError
from telethon.tl.functions.account import GetPasswordRequest

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))


def load_env(env_path: Path | None = None) -> None:
    """Load .env with override=True so updated secrets win over stale inherited env."""
    load_dotenv(env_path or (HERE / ".env"), override=True)


load_env()

from core import config, outbox  # noqa: E402

API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
REMOTE_VAR = "~/dev/side_project/projects/jarvis/var"


async def mint_for(host: str, tmp_dir: Path) -> Path:
    session_name = f"jarvis_{host}"
    base = tmp_dir / session_name
    client = TelegramClient(str(base), API_ID, API_HASH)
    try:
        await client.connect()
        qr = await client.qr_login()
        waiting = asyncio.create_task(qr.wait(60))
        await asyncio.sleep(0.5)
        r = await asyncio.to_thread(outbox.send, accept_login=qr.token, whoami=True, wait=30)
        if not r.get("ok"):
            raise RuntimeError(f"Mac Jarvis outbox did not approve login: {r.get('error')}")
        old_id = r["me"]["id"]
        try:
            await waiting
        except SessionPasswordNeededError:
            pw = os.environ.get("TG_2FA_PASSWORD", "").strip()
            if not pw:
                raise RuntimeError("TG_2FA_PASSWORD missing in .env")
            info = await client(GetPasswordRequest())
            try:
                await client.sign_in(password=pw)
            except PasswordHashInvalidError:
                raise RuntimeError(
                    f"TG_2FA_PASSWORD in .env is invalid for @{r['me']['username']} "
                    f"(2FA hint: {info.hint or 'none'}). Update TG_2FA_PASSWORD in .env and re-run."
                ) from None
        me = await client.get_me()
        if me.id != old_id:
            await client.log_out()
            raise RuntimeError(f"Wrong account logged in ({me.id} != {old_id})")
        await client.disconnect()
        path = base.with_suffix(".session")
        print(f"Minted {path.name} for @{me.username} (id={me.id})")
        return path
    finally:
        if client.is_connected():
            await client.disconnect()


def upload_session(host: str, local_path: Path) -> None:
    remote = f"{REMOTE_VAR}/{local_path.name}"
    ssh_host = config.node_ssh_host(host)
    cmd = f"mkdir -p {REMOTE_VAR} && cat > {remote} && chmod 600 {remote}"
    with local_path.open("rb") as f:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", ssh_host, cmd], stdin=f, check=True)
    if r.returncode == 0:
        print(f"Uploaded {local_path.name} -> {host} ({ssh_host}):{remote}")


async def main() -> int:
    load_env()
    known = list(config.remote_hosts())
    args = [a.strip().lower() for a in sys.argv[1:] if a.strip()]
    targets = args if args else known
    if not outbox.jarvis_running():
        print("Error: Mac Jarvis must be running locally so outbox can approve the login tokens.", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory(prefix="jarvis-mint-") as td:
        tmp = Path(td)
        for host in targets:
            path = await mint_for(host, tmp)
            upload_session(host, path)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
