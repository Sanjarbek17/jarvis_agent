import subprocess
import sys
from pathlib import Path

from core import logmask

HERE = Path(__file__).resolve().parent.parent


def test_mask_and_pipe(tmp_path):
    (tmp_path / "dev" / "x").mkdir(parents=True)
    (tmp_path / "dev" / "x" / ".env").write_text("MY_SECRET=zzTOPsecret9999\nDEBUG=true\n")
    tab = logmask.table(tmp_path / "dev")
    assert logmask.mask('{"a": "zzTOPsecret9999 true"}\n', tab) == '{"a": "[REDACTED:MY_SECRET] true"}\n'
    r = subprocess.run([sys.executable, str(HERE / "scripts" / "mask_pipe.py"), "--", "sh", "-c",
                        "echo zzTOPsecret9999; exit 3"], capture_output=True, text=True, env={"HOME": str(tmp_path)})
    assert r.returncode == 3 and r.stdout == "[REDACTED:MY_SECRET]\n"


def _pipe(args, tmp_path, **kw):
    return subprocess.run([sys.executable, str(HERE / "scripts" / "mask_pipe.py"), "--", *args],
                          capture_output=True, env={"HOME": str(tmp_path)}, **kw)


def test_mask_fails_closed():
    out = logmask.mask("secret line\n", [(None, "N")])   # a broken table
    assert out.startswith("[log line withheld") and "secret line" not in out


def test_non_utf8_byte_passes_through(tmp_path):
    r = _pipe(["sh", "-c", "printf 'a\\377b\\n'"], tmp_path)
    assert r.stdout == b"a\xffb\n"


def test_wrap_shape():
    w = logmask.wrap(["echo", "hi"])
    assert w[0] == sys.executable and w[1].endswith("scripts/mask_pipe.py") and w[2:] == ["--", "echo", "hi"]


def test_table_cache_expiry(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(logmask.secretmask, "secrets_from", lambda root: calls.append(1) or {})
    monkeypatch.setitem(logmask._CACHE, "table", [("cached-value", "N")])
    now = 1000.0
    monkeypatch.setitem(logmask._CACHE, "at", now)
    monkeypatch.setattr(logmask.time, "time", lambda: now + logmask._TTL - 1)
    assert logmask.table() == [("cached-value", "N")] and not calls
    monkeypatch.setattr(logmask.time, "time", lambda: now + logmask._TTL + 1)
    assert logmask.table() == [] and calls


def test_background_holder_of_pipe_does_not_hang(tmp_path):
    import time
    t = time.time()
    r = _pipe(["sh", "-c", "sleep 30 & echo x"], tmp_path, timeout=15)
    assert r.stdout == b"x\n" and time.time() - t < 10
