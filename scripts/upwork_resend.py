"""Show a waiting Upwork draft in @findjob17_bot (with Send/Skip buttons). Does NOT submit anything.

    python scripts/upwork_resend.py <ref>      # run it on the node that holds the Upwork login
"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from dotenv import load_dotenv  # noqa: E402

from core.paths import ROOT  # noqa: E402

load_dotenv(ROOT / ".env")
from core import upwork, upwork_bot  # noqa: E402


def notice(drafts: dict, ref: str) -> str:
    """The notice for one waiting job, with exactly the text act.py compares before a send. "" = not waiting.
    Read from the drafts file: act.py's `list` is for reading (five at a time, all in one text)."""
    hits = [d for d in drafts.values() if d.get("kind") == "job" and d.get("ref") == ref and d.get("status") == "waiting"]
    if len(hits) != 1:
        return ""
    d = hits[0]
    return (f"New Upwork job (ref {ref}): {d['title']}\n{d['url']}\n\n--- the client gets ---\n"
            f"{d.get('shown') or d['params']['cover_letter']}\n--- end ---\n\nNot sent.")


async def main(ref: str):
    file = upwork.STATE / "drafts.json"
    if not file.exists():
        sys.exit("No Upwork drafts on this machine (they are on satira).")
    text = notice(json.loads(file.read_text()), ref)
    if not text:
        sys.exit(f"Ref {ref} is not waiting (already sent, skipped or unknown). Nothing was shown.")
    print("sent, message", await upwork_bot.send_notice(text))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
