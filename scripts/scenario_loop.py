#!/usr/bin/env python
"""CLI for the Echoes of the Valley Scenario 01 Unity Builder-Critic loop (core/scenarioloop.py)."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from core import scenarioloop  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("status")
    p.add_argument("--repo", default="")

    p = sub.add_parser("start")
    p.add_argument("--repo", default="")
    p.add_argument("--host", default=scenarioloop.DEFAULT_HOST)
    p.add_argument("--max-rounds", type=int, default=scenarioloop.DEFAULT_MAX_ROUNDS)
    p.add_argument("--min-rounds", type=int, default=scenarioloop.DEFAULT_MIN_ROUNDS)
    p.add_argument("--focus", default="")
    p.add_argument("--no-git", action="store_true", help="skip committing/pushing scenario01-loop.json before queueing")

    p = sub.add_parser("record-critic")
    p.add_argument("--repo", default=".")
    p.add_argument("--verdict", required=True, choices=["REVISE", "EXTRAORDINARY", "revise", "extraordinary"])
    p.add_argument("--scores", required=True, help="JSON dict of the 6 rubric dimension scores (1-10)")
    p.add_argument("--review-file", required=True)
    p.add_argument("--summary", required=True)
    p.add_argument("--critical-issues", type=int, default=0)
    p.add_argument("--commit", default="")

    p = sub.add_parser("record-builder")
    p.add_argument("--repo", default=".")
    p.add_argument("--summary", required=True)
    p.add_argument("--screenshot", action="append", default=[], help="Screenshot PNG path relative to repo (repeatable)")
    p.add_argument("--commit", default="")

    p = sub.add_parser("record-finalized")
    p.add_argument("--repo", default=".")
    p.add_argument("--build-path", default="")
    p.add_argument("--summary", required=True)
    p.add_argument("--notified", action="store_true")
    p.add_argument("--commit", default="")

    p = sub.add_parser("queue-next")
    p.add_argument("--repo", default=".")
    p.add_argument("--after", default="")
    p.add_argument("--skip-git-check", action="store_true")

    p = sub.add_parser("stop")
    p.add_argument("--repo", default="")
    p.add_argument("--reason", default="stopped by user")

    a = ap.parse_args()
    repo = Path(a.repo).resolve() if getattr(a, "repo", "") else scenarioloop.default_repo()

    try:
        if a.cmd == "status":
            print(scenarioloop.status_text(repo))
            return 0
        if a.cmd == "start":
            res = scenarioloop.start_loop(
                repo,
                host=a.host,
                max_rounds=a.max_rounds,
                min_rounds=a.min_rounds,
                focus=a.focus,
                commit_and_push=not a.no_git,
            )
            print(json.dumps(res))
            return 0
        if a.cmd == "record-critic":
            scores = json.loads(a.scores)
            res = scenarioloop.record_critic(
                repo,
                verdict=a.verdict,
                scores=scores,
                review_file=a.review_file,
                summary=a.summary,
                critical_issues=a.critical_issues,
                commit_sha=a.commit,
            )
            print(json.dumps(res))
            return 0
        if a.cmd == "record-builder":
            res = scenarioloop.record_builder(
                repo,
                a.summary,
                screenshots=a.screenshot or None,
                commit_sha=a.commit,
            )
            print(json.dumps(res))
            return 0
        if a.cmd == "record-finalized":
            res = scenarioloop.record_finalized(
                repo,
                build_path=a.build_path,
                summary=a.summary,
                notified=a.notified,
                commit_sha=a.commit,
            )
            print(json.dumps(res))
            return 0
        if a.cmd == "queue-next":
            res = scenarioloop.queue_next(repo, after_ref=a.after, skip_git_check=a.skip_git_check)
            print(json.dumps(res))
            return 0
        if a.cmd == "stop":
            res = scenarioloop.stop_loop(repo, reason=a.reason)
            print(json.dumps(res))
            return 0
    except Exception as e:
        print(f"scenario_loop.py error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
