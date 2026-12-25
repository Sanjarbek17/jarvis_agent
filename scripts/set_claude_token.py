"""Save the Claude token that all Jarvis servers use (from `claude setup-token`).

    claude setup-token                      # once, on the Mac; prints sk-ant-...
    .venv/bin/python scripts/set_claude_token.py             # asks you to paste it, then press Enter
    .venv/bin/python scripts/set_claude_token.py sk-ant-...   (or pipe it on stdin)

It lands in var/state/claude_token.json, which Jarvis syncs to andijon and namangan;
there it is put into CLAUDE_CODE_OAUTH_TOKEN for every `claude` Jarvis starts.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import accounts  # noqa: E402

if len(sys.argv) > 1:
    token = sys.argv[1]
elif sys.stdin.isatty():
    # typed by hand: ask for it and take one line (getpass keeps the secret off the screen, no Ctrl-D needed)
    import getpass
    token = getpass.getpass("Paste your Claude token (sk-ant-...) and press Enter: ")
else:
    token = sys.stdin.read()
try:
    accounts.save_claude_token(token)
except ValueError as e:
    sys.exit(f"error: {e}")
print(f"saved to {accounts.CLAUDE_TOKEN_FILE}; it syncs to the servers within a minute or so")
