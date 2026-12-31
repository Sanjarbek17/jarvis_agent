"""No test reaches a real outside address (ticket 75d52384). install() blocks every lookup of, and connection to,
anything but this machine, and notes it in `reached`; conftest.py then fails the test. Raising alone isn't enough: the
code under test often swallows network errors, or runs in a background task nobody waits for.
The same for starting, stopping or restarting this machine's real Jarvis services: with the real nodes out of reach,
three tests' failover loop started a second Jarvis on namangan, which queued running tickets again."""
import os
import socket
import subprocess
import traceback

import pytest

reached: list[str] = []
_installed = False


def _here(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    return host in (None, "", "localhost", "::1", "::", "0.0.0.0") or str(host).startswith("127.")


def _note(host, port=None) -> None:
    host = host.decode(errors="replace") if isinstance(host, bytes) else host
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep
    # the project's own lines, but not core/config.py's IPv4 wrapper of getaddrinfo, which is on every lookup (so
    # nothing is left when asyncio looked it up in a thread: the address then says enough)
    frames = [f"{f.filename.removeprefix(root)}:{f.lineno}" for f in traceback.extract_stack()
              if f.filename.startswith(root) and ".venv" not in f.filename
              and f.filename not in (__file__, os.path.join(root, "core", "config.py"))]
    reached.append(f"{host}{f':{port}' if port else ''}" + (f" (from {' > '.join(frames[-3:])})" if frames else ""))


def fail_if_reached() -> None:
    if reached:
        seen = "; ".join(dict.fromkeys(reached))
        reached.clear()
        pytest.fail(f"test reached for a real outside address or the real Jarvis, stub what calls it: {seen}", pytrace=False)


def _touches_jarvis(cmd) -> bool:
    """A `systemctl start/stop/restart/enable/...` of a real Jarvis service, not of the throwaway units tests make."""
    if isinstance(cmd, (str, bytes, os.PathLike)):
        return False
    words = [os.fsdecode(w) for w in cmd]
    return bool(words) and os.path.basename(words[0]) == "systemctl" \
        and any(w in ("start", "stop", "restart", "try-restart", "reload", "reload-or-restart", "enable", "disable", "kill")
                for w in words) \
        and any(w.removesuffix(".service") in ("jarvis", "jarvis-node", "jarvis-app-tunnel", "jarvis-proxy") for w in words)


def install() -> None:
    global _installed
    if _installed:                           # a second call would wrap the wrappers
        return
    _installed = True
    real_popen = subprocess.Popen.__init__

    def popen(self, args, *a, **kw):
        if _touches_jarvis(args):
            _note(" ".join(map(os.fsdecode, args)))
            raise OSError("tests may not start or stop the real Jarvis")
        real_popen(self, args, *a, **kw)
    subprocess.Popen.__init__ = popen

    def lookup(real):
        def guarded(host, *a, **kw):
            if _here(host):
                return real(host, *a, **kw)
            _note(host, a[0] if a else kw.get("port"))
            raise socket.gaierror(socket.EAI_NONAME, f"tests may not look up {host!r}")
        return guarded

    def send(real):
        def guarded(self, *a):
            address = a[-1]                  # sendto(data[, flags], address)
            if self.family in (socket.AF_INET, socket.AF_INET6) and not _here(address[0]):
                _note(*address[:2])
                raise OSError(f"tests may not connect to {address[0]!r}")
            return real(self, *a)
        return guarded

    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex"):
        setattr(socket, name, lookup(getattr(socket, name)))
    for name in ("connect", "connect_ex", "sendto"):
        setattr(socket.socket, name, send(getattr(socket.socket, name)))
