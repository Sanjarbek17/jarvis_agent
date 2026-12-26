#!/usr/bin/env python
"""CLI for the generic Builder-Critic loop (core/bcloop.py). Workers call record-*/queue-next/status."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from core import bcloop  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--repo", default=".")
        p.add_argument("--slug", default="")
        return p

    p = sub.add_parser("start")
    p.add_argument("--project", required=True)
    p.add_argument("--goal", required=True)
    p.add_argument("--repo", default="")
    p.add_argument("--slug", default="")
    p.add_argument("--test-plan", default="")
    p.add_argument("--focus", default="")
    p.add_argument("--host", default="")
    p.add_argument("--max-rounds", type=int, default=bcloop.DEFAULT_MAX_ROUNDS)
    p.add_argument("--min-rounds", type=int, default=bcloop.DEFAULT_MIN_ROUNDS)
    p.add_argument("--dimensions", default="", help="comma-separated rubric dimensions")
    p.add_argument("--min-score", type=float, default=bcloop.DEFAULT_MIN_SCORE)
    p.add_argument("--min-average", type=float, default=bcloop.DEFAULT_MIN_AVERAGE)
    p.add_argument("--no-git", action="store_true")

    p = common(sub.add_parser("init"))
    p.add_argument("--state", required=True, help="base64 state blob from the Builder prompt")
    common(sub.add_parser("status"))
    p = common(sub.add_parser("record-builder"))
    p.add_argument("--summary", required=True)
    p.add_argument("--commit", default="")
    p = common(sub.add_parser("record-critic"))
    p.add_argument("--verdict", required=True, choices=["REVISE", "PASS", "revise", "pass"])
    p.add_argument("--scores", required=True, help="JSON dict of dimension scores (1-10)")
    p.add_argument("--review-file", required=True)
    p.add_argument("--summary", required=True)
    p.add_argument("--critical-issues", type=int, default=0)
    p.add_argument("--commit", default="")
    p = common(sub.add_parser("queue-next"))
    p.add_argument("--after", default="")
    p.add_argument("--skip-git-check", action="store_true")
    p = common(sub.add_parser("stop"))
    p.add_argument("--reason", default="stopped by user")

    a = ap.parse_args()
    try:
        repo = Path(a.repo).resolve() if a.repo else None
        if a.cmd == "status":
            print(bcloop.status_text(repo, slug=a.slug))
        elif a.cmd == "init":
            print(json.dumps(bcloop.init_state(repo, a.state), indent=2))
        elif a.cmd == "start":
            dims = [d.strip() for d in a.dimensions.split(",") if d.strip()] or None
            print(json.dumps(bcloop.start_loop(
                repo, project=a.project, goal=a.goal, slug=a.slug, test_plan=a.test_plan, focus=a.focus,
                host=a.host, max_rounds=a.max_rounds, min_rounds=a.min_rounds, dimensions=dims,
                min_score=a.min_score, min_average=a.min_average, commit_and_push=not a.no_git), indent=2))
        elif a.cmd == "record-builder":
            print(json.dumps(bcloop.record_builder(repo, a.summary, slug=a.slug, commit_sha=a.commit), indent=2))
        elif a.cmd == "record-critic":
            print(json.dumps(bcloop.record_critic(
                repo, verdict=a.verdict, scores=json.loads(a.scores), review_file=a.review_file, summary=a.summary,
                slug=a.slug, critical_issues=a.critical_issues, commit_sha=a.commit), indent=2))
        elif a.cmd == "queue-next":
            print(json.dumps(bcloop.queue_next(repo, slug=a.slug, after_ref=a.after, skip_git_check=a.skip_git_check), indent=2))
        elif a.cmd == "stop":
            print(json.dumps(bcloop.stop_loop(repo, slug=a.slug, reason=a.reason), indent=2))
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
