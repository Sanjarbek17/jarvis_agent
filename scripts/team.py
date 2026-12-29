#!/usr/bin/env python
"""Team work of several employees on one piece of work (core/teamwork.py).

    team.py launch <slug> --project P --repo DIR --goal G --plan-file F --part emp="what it does" ... [--integrator emp] [--tester emp]
    team.py plan|decisions|owners|show <slug>
    team.py claim <slug> <emp> <path>
    team.py decide <slug> <emp> "<text>"
    team.py message <slug> <from> <to> "<text>"      team.py inbox <slug> <emp>
    team.py check <slug> <emp>      the branch only changes files <emp> owns
    team.py join <slug>             integrator: merge all parts into join-<slug>, nothing overwritten
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from core import teamwork  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("launch")
    p.add_argument("slug")
    p.add_argument("--project", required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--goal", required=True)
    p.add_argument("--plan-file", required=True)
    p.add_argument("--part", action="append", required=True, help='employee="their part"')
    p.add_argument("--integrator", default="")
    p.add_argument("--tester", default="", help="a member who checks the joined result after the integrator")
    p.add_argument("--base", default="dev")
    for n in ("plan", "decisions", "owners", "show", "join"):
        sub.add_parser(n).add_argument("slug")
    p = sub.add_parser("claim")
    for x in ("slug", "emp", "path"):
        p.add_argument(x)
    p = sub.add_parser("decide")
    for x in ("slug", "emp", "text"):
        p.add_argument(x)
    p = sub.add_parser("message")
    for x in ("slug", "sender", "to", "text"):
        p.add_argument(x)
    for n in ("inbox", "check"):
        p = sub.add_parser(n)
        p.add_argument("slug")
        p.add_argument("emp")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "launch":
            parts = dict(x.split("=", 1) for x in a.part)
            t = teamwork.launch(a.slug, a.project, a.repo, a.goal, parts, Path(a.plan_file).read_text(), a.integrator, a.base, tester=a.tester)
            print(json.dumps(t["tickets"]))
        elif a.cmd == "plan":
            print(teamwork.plan(a.slug))
        elif a.cmd == "decisions":
            print(teamwork.decisions(a.slug), end="")
        elif a.cmd == "owners":
            print(json.dumps(teamwork.owners(a.slug), indent=1))
        elif a.cmd == "show":
            print(json.dumps(teamwork.load(a.slug), indent=1))
        elif a.cmd == "claim":
            print("claimed", teamwork.claim(a.slug, a.emp, a.path))
        elif a.cmd == "decide":
            teamwork.decide(a.slug, a.emp, a.text)
        elif a.cmd == "message":
            teamwork.message(a.slug, a.sender, a.to, a.text)
        elif a.cmd == "inbox":
            print(teamwork.inbox(a.slug, a.emp) or "(no messages)", end="")
        elif a.cmd == "check":
            t = teamwork.load(a.slug)
            bad = teamwork.violations(a.slug, a.emp, teamwork.changed_files(Path(t["repo"]), t["base"],
                                                                            t["members"][a.emp]["branch"]))
            print("OK" if not bad else "NOT OK, not yours: " + ", ".join(bad))
            return 1 if bad else 0
        else:
            r = teamwork.join(a.slug)
            print(json.dumps(r, indent=1))
            return 0 if r["ok"] else 1
    except (ValueError, KeyError) as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
