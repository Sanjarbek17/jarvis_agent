"""mask_pipe.py -- <command...>: run the command, pass its output through core.logmask line by line.

Used in front of every worker so the secret values of the .env files never reach var/logs. Exit code and signals
(TERM/INT/HUP) go to the command; it keeps its own stdin/cwd/env.
"""
import signal
import subprocess
import sys
import threading
from pathlib import Path

DRAIN_SECONDS = 2.0

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core import logmask  # noqa: E402


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        return 2
    try:
        logmask.table(fresh=True)
    except Exception:
        pass
    child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda s, _f: child.send_signal(s))
    out = sys.stdout.buffer

    def pump():
        for raw in iter(child.stdout.readline, b""):
            text = raw.decode("utf-8", errors="surrogateescape")
            out.write(logmask.mask(text).encode("utf-8", errors="surrogateescape"))
            out.flush()

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    rc = child.wait()
    # A background process that inherited the pipe keeps it open after the worker exits: drain briefly, then leave.
    reader.join(DRAIN_SECONDS)
    return rc if rc >= 0 else 128 - rc


if __name__ == "__main__":
    sys.exit(main())
