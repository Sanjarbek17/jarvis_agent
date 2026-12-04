"""Save the Claude token that all Jarvis servers use (from `claude setup-token`).

    claude setup-token                      # once, on the Mac; prints sk-ant-...
    .venv/bin/python scripts/set_claude_token.py sk-ant-...   (or pipe it on stdin)

It lands in var/state/claude_token.json, which Jarvis syncs to andijon and namangan;
there it is put into CLAUDE_CODE_OAUTH_TOKEN for every `claude` Jarvis starts.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import accounts  # noqa: E402

token = sys.argv[1] if len(sys.argv) > 1 else sys.stdin.read()
accounts.save_claude_token(token)
print(f"saved to {accounts.CLAUDE_TOKEN_FILE}; it syncs to the servers within a minute or so")
