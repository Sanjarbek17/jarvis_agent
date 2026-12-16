#!/usr/bin/env python
"""Auto-create private GitHub repos for local-only projects and sync dev + .env/secrets across nodes.

Usage:
    .venv/bin/python scripts/sync_repos.py                  # sync all projects
    .venv/bin/python scripts/sync_repos.py --local-only     # only projects without a GitHub remote yet
    .venv/bin/python scripts/sync_repos.py --project Game   # single project
    .venv/bin/python scripts/sync_repos.py --dry-run        # inspect without creating/pushing/syncing
    .venv/bin/python scripts/sync_repos.py --no-remote      # create/push GitHub repos only, skip SSH sync
"""
import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from core import config, gitsync  # noqa: E402
from core.config import PROJECTS, reload_projects  # noqa: E402


def _format_result(r: dict) -> str:
    proj = r.get("project", "")
    prefix = f"[{proj}] " if proj else ""
    repo = r.get("repo", r.get("folder", "?"))
    action = r.get("action", "?")
    parts = [f"{prefix}{repo}: {action}"]
    if slug := r.get("slug"):
        parts.append(f"github={slug}")
    if pushed := r.get("pushed"):
        parts.append(f"pushed={','.join(pushed)}")
    if local_dev := r.get("local_dev"):
        parts.append(f"local_dev={local_dev.get('status')}")
    if sec := r.get("secret_files"):
        parts.append(f"secrets={len(sec)}")
    if hosts := r.get("hosts"):
        h_strs = []
        for h, info in hosts.items():
            bits = []
            if "git" in info:
                bits.append(info["git"].get("status", "?"))
            if "secrets" in info:
                s = info["secrets"]
                bits.append(f"sec={s.get('count', 0)}" if s.get("ok") else f"sec_err={s.get('error', '?')}")
            h_strs.append(f"{h}({', '.join(bits)})")
        if h_strs:
            parts.append("hosts=" + "; ".join(h_strs))
    if not r.get("ok", True):
        parts.append(f"ERROR={r.get('secrets') or r.get('error') or action}")
    return " | ".join(parts)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", help="Sync a single project name from config/projects.json")
    ap.add_argument("--local-only", action="store_true", help="Only process repos without a GitHub remote yet")
    ap.add_argument("--dry-run", action="store_true", help="Show what would happen without modifying anything")
    ap.add_argument("--no-remote", action="store_true", help="Skip SSH syncing to remote server nodes")
    ap.add_argument("--secrets-only", action="store_true", help="Only sync .env/secret files over SSH")
    ap.add_argument("--projects-file", help="Path to projects.json (defaults to config/projects.json)")
    args = ap.parse_args()

    if args.projects_file:
        config.PROJECTS_FILE = Path(args.projects_file)
        config._projects["mtime"] = 0.0
    hosts = () if args.no_remote else None
    reload_projects()

    if args.project:
        match = next((p for p in PROJECTS if p.lower() == args.project.strip().lower()), None)
        if not match:
            print(f"Unknown project: {args.project}", file=sys.stderr)
            return 2
        results = gitsync.sync_project(
            match, hosts=hosts, dry_run=args.dry_run, secrets_only=args.secrets_only
        )
        for r in results:
            r["project"] = match
    else:
        results = gitsync.sync_all_projects(
            hosts=hosts,
            dry_run=args.dry_run,
            local_only=args.local_only,
            secrets_only=args.secrets_only,
        )

    failures = 0
    for r in results:
        print(_format_result(r))
        if not r.get("ok", True):
            failures += 1
        for hinfo in (r.get("hosts") or {}).values():
            if hinfo.get("git") and not hinfo["git"].get("ok", True):
                failures += 1
            if hinfo.get("secrets") and not hinfo["secrets"].get("ok", True):
                failures += 1

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
