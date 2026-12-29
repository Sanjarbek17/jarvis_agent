"""Show a waiting Upwork draft in @findjob17_bot (with Send/Skip buttons). Does NOT submit anything.

    python scripts/upwork_resend.py <ref>      # run it on the node that holds the Upwork login
"""
import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from dotenv import load_dotenv  # noqa: E402

from core.paths import ROOT  # noqa: E402

load_dotenv(ROOT / ".env")
from core import upwork, upwork_bot  # noqa: E402


async def main(ref: str):
    out = await upwork.run("list")
    m = re.search(rf"(?:^|\n)(.*?\bref {re.escape(ref)}\b.*?)(?=\n(?:New Upwork job|.*\bref \d+\b)|\Z)", out, re.S)
    if not m:
        sys.exit(f"No draft with ref {ref} here. upwork list said: {out[:300]}")
    text = m.group(1).strip()
    if not text.lower().startswith("new upwork job"):
        text = f"New Upwork job (ref {ref})\n{text}"
    print("sent, message", await upwork_bot.send_notice(text))

asyncio.run(main(sys.argv[1]))
