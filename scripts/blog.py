#!/usr/bin/env python
"""Ideas and drafts for Sanjar's Telegram blog (core/blog.py), for the worker that finds or writes one.

    .venv/bin/python scripts/blog.py list
    .venv/bin/python scripts/blog.py idea --title T --who W --why W --against A [--sources S]
    .venv/bin/python scripts/blog.py draft --title T --text-file F (--idea I4 | --ref B3) [--sources S]

idea sends Sanjar an idea to debate with Jarvis. A new draft is refused unless it names an idea he agreed to (--idea).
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
    p = sub.add_parser("idea")
    for name in ("title", "who", "why", "against"):
        p.add_argument(f"--{name}", required=True)
    p.add_argument("--sources", default="")
    p = sub.add_parser("draft")
    p.add_argument("--title", required=True)
    p.add_argument("--text-file", required=True)
    p.add_argument("--sources", default="")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--idea", default="", help="the agreed idea this new draft is about")
    which.add_argument("--ref", default="", help="the draft this is a new version of")
    a = ap.parse_args()
    note = {"action": a.action}
    if a.action == "idea":
        note.update(title=a.title, who=a.who, why=a.why, against=a.against, sources=a.sources)
    if a.action == "draft":
        text = Path(a.text_file).read_text().strip()
        from core import blog           # this machine's .env files too: the one running Jarvis may not have them
        if why := blog.problem(text):
            print(f"not sent: {why}", file=sys.stderr)
            return 1
        note.update(title=a.title, text=text, sources=a.sources, ref=a.ref, idea=a.idea)
    res = outbox.send(blog=note)
    if not res.get("blog"):             # a Jarvis without this code answers ok and does nothing
        print(f"NOT DONE: {res.get('error') or 'the running Jarvis does not know blog drafts yet'}", file=sys.stderr)
        return 1
    print(res["blog"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
