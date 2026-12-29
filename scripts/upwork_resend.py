"""Show a waiting Upwork draft in @findjob17_bot (with Send/Skip buttons). Does NOT submit anything.

    python scripts/upwork_resend.py <ref>      # run it on the node that holds the Upwork login
    python scripts/upwork_resend.py --all      # every waiting job, in the current notice format

The 24-hour auto-skip clock is not restarted: when a job has no first-sent time yet, the time its proposal
file was written (the notice went out then) is used.
"""
import asyncio
import json
import sys
import time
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


def _created(drafts: dict, ref: str) -> float:
    for d in drafts.values():
        if d.get("ref") == ref and d.get("file"):
            try:
                return min((upwork.DEV / "upwork_job" / d["file"]).stat().st_mtime, time.time())
            except OSError:
                pass
    return time.time()


async def main(ref: str):
    file = upwork.STATE / "drafts.json"
    if not file.exists():
        sys.exit("No Upwork drafts on this machine (they are on satira).")
    drafts = json.loads(file.read_text())
    refs = sorted({d["ref"] for d in drafts.values() if d.get("kind") == "job" and d.get("status") == "waiting"}) \
        if ref == "--all" else [ref]
    for r in refs:
        text = notice(drafts, r)
        if not text:
            print(f"Ref {r} is not waiting (already sent, skipped or unknown). Nothing was shown.")
            continue
        if not upwork_bot._pending().get(r, {}).get("sent") and not upwork_bot._full_path(r).exists():
            upwork_bot._mark(r, sent=_created(drafts, r))
        print(r, "sent, message", await upwork_bot.send_notice(text))
        await asyncio.sleep(1.2)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
