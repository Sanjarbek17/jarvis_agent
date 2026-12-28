#!/usr/bin/env python3
"""Ask another node's agent to schedule its safe restart (ticket bbe9f11e): scripts/ask_safe_restart.py <node>

Used by scripts/safe_restart_namangan.sh when this node can't SSH to the one running Jarvis."""
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core.paths import ROOT  # noqa: E402
load_dotenv(ROOT / ".env")     # the cluster token

from core import cluster  # noqa: E402


def main(argv: list[str]) -> int:
    host = argv[0].strip().lower() if argv else ""
    ticket = argv[1].strip() if len(argv) > 1 else ""
    url = cluster.node_urls().get(host)
    if not url or not cluster.cluster_token():
        print(f"ERROR: no node address or cluster token for {host!r}", file=sys.stderr)
        return 1
    try:
        kwargs = {"json": {"ticket": ticket}} if ticket else {}
        r = httpx.post(f"{url}/cluster/safe_restart", headers=cluster.auth_headers(), timeout=45.0, **kwargs)
        data = r.json() if "json" in r.headers.get("content-type", "") else {}
    except (httpx.HTTPError, ValueError) as e:
        print(f"ERROR: {host}'s node agent: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    ok = r.status_code == 200 and data.get("ok") is True
    print(data.get("output") or f"HTTP {r.status_code}", file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
