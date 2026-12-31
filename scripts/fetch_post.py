"""Download the media of a public Telegram channel post through the running Jarvis (read-only).

    python scripts/fetch_post.py https://t.me/<channel>/<number> --out <path>

Prints a JSON result: {"ok", "path", "size", "sha256", "name"} or {"ok": false, "error", "size"?}.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from core import outbox  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("link")
ap.add_argument("--out", required=True)
ap.add_argument("--wait", type=float, default=1800)
a = ap.parse_args()
res = outbox.fetch_post(a.link, a.out, a.wait)
print(json.dumps(res))
sys.exit(0 if res.get("ok") else 1)
