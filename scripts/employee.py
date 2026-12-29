#!/usr/bin/env python
"""Employees (core/employees.py), for workers and the terminal.

    employee.py list
    employee.py show <id> [--project P]          job, rules and the memory a run on P would load
    employee.py remember <id> (--general | --project P) "<lesson>"
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from core import employees  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    p = sub.add_parser("show")
    p.add_argument("id")
    p.add_argument("--project", default="")
    p = sub.add_parser("remember")
    p.add_argument("id")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--general", action="store_true")
    g.add_argument("--project")
    p.add_argument("text")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "list":
            for k, e in employees.staff().items():
                print(f"{k}: {e['name']} - {e['job']}")
        elif a.cmd == "show":
            print(employees.prompt_block(employees.resolve(a.id), a.project or "(no project)"))
        else:
            print(employees.remember(a.id, a.text, "" if a.general else a.project))
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
