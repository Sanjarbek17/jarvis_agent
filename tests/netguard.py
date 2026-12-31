"""No test reaches a real outside address (ticket 75d52384). install() blocks every lookup of, and connection to,
anything but this machine, and notes it in `reached`; conftest.py then fails the test. Raising alone isn't enough: the
code under test often swallows network errors, or runs in a background task nobody waits for."""
import os
import socket
import traceback

reached: list[str] = []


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


def install() -> None:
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
