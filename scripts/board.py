#!/usr/bin/env python
"""The boards kept on the Mac (core/localboard.py), for workers, skills and the terminal.

    .venv/bin/python scripts/board.py list <project> [--all]
    .venv/bin/python scripts/board.py show <ref>
    .venv/bin/python scripts/board.py add <project> <title> [--text-file F | --text T] [--sprint S] [--queue]
                                          [--start-after "YYYY-MM-DD HH:MM" | HH:MM] [--after <ref>] [--host mac] [--employee <id>]
    .venv/bin/python scripts/board.py edit <ref> [--title T] [--text-file F | --text T] [--sprint S] [--status S]
                                          [--start-after ...] [--after <ref>] [--host mac|andijon|namangan|""] [--employee <id>|""] [--queue]
    .venv/bin/python scripts/board.py log <ref> <line>...

--text-file - reads the text from stdin. Only Jarvis moves a ticket's Jarvis state; `add --queue` hands a
new ticket to it. --after <ref>: not started before that ticket is finished (Done); use it, not a guessed
--start-after time, when a ticket must wait for another one. --host: the machine a ticket runs on
when set explicitly at creation (e.g. via add_task on_mac); "" = the project's own. Workers on a server
must never reassign a non-Mac project's ticket to `--host mac` (rejected by `edit`).
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from core import board, employees, localboard, origin, relay  # noqa: E402

CLOSED = ("done", "dropped", "cancelled", "canceled")


def _text(a) -> str | None:
    if a.text_file == "-":
        return sys.stdin.read()
    if a.text_file:
        return Path(a.text_file).read_text()
    return a.text


def relayed(argv: list[str], url: str) -> int:
    """This node doesn't run Jarvis (e.g. a worker on the Mac while Namangan runs it): its boards.db is a copy the
    next sync overwrites, so the command runs on the node that does (ticket 757ea014). A --text-file goes as stdin."""
    args, stdin, i = [], "", 0
    while i < len(argv):
        a = argv[i]
        path = a.split("=", 1)[1] if a.startswith("--text-file=") else argv[i + 1] if a == "--text-file" and i + 1 < len(argv) else None
        if path is not None:
            stdin = sys.stdin.read() if path == "-" else Path(path).read_text()
            args += ["--text-file", "-"]
            i += 1 if a.startswith("--text-file=") else 2
            continue
        args.append(a)
        i += 1
    res = relay.post(url, "/relay/board", {"argv": args, "stdin": stdin}, timeout=60)
    if "rc" not in res:
        print(f"board.py: {res.get('error') or 'no answer'}", file=sys.stderr)
        return 1
    sys.stdout.write(res.get("out") or "")
    sys.stderr.write(res.get("err") or "")
    return int(res["rc"])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list")
    p.add_argument("project")
    p.add_argument("--all", action="store_true", help="finished tickets too")
    sub.add_parser("show").add_argument("ref")
    for name in ("add", "edit"):
        p = sub.add_parser(name)
        p.add_argument("project" if name == "add" else "ref")
        p.add_argument("title", nargs=None if name == "add" else "?")
        p.add_argument("--title", dest="new_title")
        p.add_argument("--text")
        p.add_argument("--text-file")
        p.add_argument("--sprint")
        p.add_argument("--status")
        p.add_argument("--queue", action="store_true")
        if name == "add":
            p.add_argument("--parent", help="the ticket whose worker files this one (set automatically from "
                                            "$JARVIS_OWNER): it inherits where Sanjar asked, so its result reaches him there")
            p.add_argument("--by-sanjar", action="store_true",
                           help="Sanjar asked for this himself: it is not held while a report waits for him (core/showfirst.py)")
        p.add_argument("--start-after", help='not started before this local time: "YYYY-MM-DD HH:MM", or HH:MM '
                                             '(today, or tomorrow if that time has passed); "" clears it')
        p.add_argument("--after", help='not started before this other ticket (its ref) is finished; "" clears it')
        p.add_argument("--prev", help='the ticket this one continues (earlier step of the same piece of work, shown as its story); "" clears it')
        p.add_argument("--employee", help='assign the ticket to an employee (scripts/employee.py list); "" = none')
        p.add_argument("--host", help='the machine this ticket must run on: mac or a server name; "" = its project\'s')
    p = sub.add_parser("log")
    p.add_argument("ref")
    p.add_argument("lines", nargs="+")
    a = ap.parse_args()
    if getattr(a, "host", None) is not None:
        try:
            a.host = board.clean_host(a.host)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1
    if getattr(a, "employee", None) is not None:
        try:
            a.employee = employees.resolve(a.employee)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1
    if a.cmd == "add" and a.host == "mac" and os.environ.get("JARVIS_OWNER") and board.project_host(a.project) != "mac":
        print(f"Cannot add {a.project} ticket with --host mac from a worker: {a.project} runs on "
              f"{board.project_host(a.project)}, not the Mac.", file=sys.stderr)
        return 1
    argv = sys.argv[1:]
    if a.cmd == "add" and not a.parent and (owner := os.environ.get("JARVIS_OWNER", "").strip()):
        a.parent = owner
        argv += ["--parent", owner]            # the node that runs Jarvis files it, and has no $JARVIS_OWNER
    if url := relay.target_retrying():
        return relayed(argv, url)
    stale = relay.configured() and not relay.runs_jarvis_here()   # no node answered: this copy may be old (ticket 5908d9fc)

    if a.cmd == "list":
        if not localboard.is_local(a.project):
            print(f"{a.project} isn't a board on the Mac", file=sys.stderr)
            return 1
        for t in localboard.tickets(a.project):
            if a.all or t.status.lower() not in CLOSED:
                print(t.line())
        return 0
    if a.cmd == "add":
        if not localboard.is_local(a.project):
            print(f"{a.project} isn't a board on the Mac", file=sys.stderr)
            return 1
        if bad := [r for r in (x.strip() for x in (a.after or "").split(",")) if r and not localboard.get(r)]:
            print(f"No ticket {bad[0]} on the boards on the Mac", file=sys.stderr)
            return 1
        t = localboard.add_ticket(a.project, a.title, _text(a) or "", queued=a.queue, status=a.status or "",
                                  sprint=a.sprint or "", start_after=start_time(a.start_after or ""),
                                  after=(a.after or "").strip().lower(), host=a.host or "",
                                  employee=a.employee or "", prev=a.prev or "", by_sanjar=a.by_sanjar)
        origin.inherit(t.ref, a.parent)
        print(t.ref)
        return 0
    t = localboard.get(a.ref)
    if not t:
        print(f"No ticket {a.ref} on the boards on the Mac"
              + (" (the node running Jarvis didn't answer, and this node's copy of the boards can be out of date: "
                 "try again in a minute)" if stale else ""), file=sys.stderr)
        return 1
    if a.cmd == "show":
        d = localboard.details(t.ref)
        print(f"{t.ref} [{t.project}] {t.title}\nStatus: {t.status or '?'}   Jarvis: {t.jarvis or '-'}"
              f"   Sprint: {t.sprint or '-'}   Due: {t.due or '-'}"
              + (f"   Starts after: {t.start_after}" if t.start_after else "")
              + (f"   After ticket: {t.after}" if t.after else "")
              + (f"   Runs on: {board.host_label(t.host)}" if t.host else "")
              + (f"   Employee: {t.employee}" if t.employee else ""))
        if t.note:
            print(f"Note: {t.note}")
        if d["notion_url"]:
            label = "Old Notion page (images and files only there)" if "notion." in d["notion_url"] else "Original page"
            print(f"{label}: {d['notion_url']}")
        print("\n" + d["text"])
        if d["log"]:
            print("\n--- log ---\n" + "\n".join(e["line"] for e in d["log"]))
    elif a.cmd == "edit":
        if a.host == "mac" and board.project_host(t.project) != "mac" and board.pinned_to(t) != "mac":
            print(f"Cannot set --host mac on {t.ref} [{t.project}]: {t.project} runs on "
                  f"{board.project_host(t.project)}, not the Mac (only tickets explicitly created with on_mac may run there).",
                  file=sys.stderr)
            return 1
        fields = {"title": a.new_title or a.title, "body": _text(a), "sprint": a.sprint, "status": a.status,
                  "start_after": None if a.start_after is None else start_time(a.start_after),
                  "after": None if a.after is None else a.after.strip().lower(), "host": a.host,
                  "employee": a.employee, "prev": (a.prev or "").strip().lower() if a.prev is not None else None}
        if bad := [r for r in (x.strip() for x in (fields["after"] or "").split(",")) if r and not localboard.get(r)]:
            print(f"No ticket {bad[0]} on the boards on the Mac", file=sys.stderr)
            return 1
        if a.queue:        # hand an existing, idle ticket to Jarvis (ticket 76a71d75: queue it once its prerequisite is live)
            if t.jarvis in ("Queued", "Working"):
                print(f"{t.ref} is already {t.jarvis}", file=sys.stderr)
                return 1
            fields["jarvis"] = "Queued"
        localboard.set_fields(t.ref, **{k: v for k, v in fields.items() if v is not None})
    else:
        localboard.append_log(t.page_id, a.lines)
    return 0


def start_time(text: str, now: float | None = None) -> str:
    """--start-after as "YYYY-MM-DD HH:MM" local time. HH:MM alone: the next time it comes."""
    import time
    text = text.strip()
    if not text:
        return ""
    now = time.time() if now is None else now
    if len(text) <= 5:
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        at = time.mktime(time.strptime(f"{day} {text}", "%Y-%m-%d %H:%M"))
        if at <= now:
            at += 86400
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(at))
    return time.strftime("%Y-%m-%d %H:%M", time.strptime(text[:16], "%Y-%m-%d %H:%M"))


if __name__ == "__main__":
    sys.exit(main())
