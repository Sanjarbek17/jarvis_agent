#!/usr/bin/env python
"""Drafts for Sanjar's Telegram blog (core/blog.py), for the worker that writes one.

    .venv/bin/python scripts/blog.py list
    .venv/bin/python scripts/blog.py draft --title T --text-file F [--sources S] [--ref B3]

draft shows Sanjar the text in his chat with Jarvis (--ref: the new version of a draft he wanted changed). It can't post to
the channel: only his own OK in the chat does. Works from every server: the outbox passes it to the one running Jarvis.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from core import outbox  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="action", required=True)
    sub.add_parser("list")
    p = sub.add_parser("draft")
    p.add_argument("--title", required=True)
    p.add_argument("--text-file", required=True)
    p.add_argument("--sources", default="")
    p.add_argument("--ref", default="")
    a = ap.parse_args()
    note = {"action": a.action}
    if a.action == "draft":
        text = Path(a.text_file).read_text().strip()
        from core import blog           # this machine's .env files too: the one running Jarvis may not have them
        if why := blog.problem(text):
            print(f"not sent: {why}", file=sys.stderr)
            return 1
        note.update(title=a.title, text=text, sources=a.sources, ref=a.ref)
    res = outbox.send(blog=note)
    if not res.get("blog"):             # a Jarvis without this code answers ok and does nothing
        print(f"NOT DONE: {res.get('error') or 'the running Jarvis does not know blog drafts yet'}", file=sys.stderr)
        return 1
    print(res["blog"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
