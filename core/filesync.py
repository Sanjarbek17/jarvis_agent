"""Copy a ticket's .env files and non-git folders between Jarvis nodes over the node agent (ticket 470a5b11).

Used to be `ssh`/`rsync` from the active node. The fleet's Headscale policy lets servers SSH only along the backup
ring, so with a theatre server (e.g. Satira) holding Jarvis those copies failed ("Host key verification failed")
and workers on other nodes ran with stale secrets. The node agent's bearer-authenticated API (HTTPS, or the SSH
RPC fallback) carries them instead: both sides use these helpers, packing into a gzip tar sent as base64.
"""
import base64
import fnmatch
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

# never copied with a folder: rebuilt per machine, or secrets that go through pack_env()
EXCLUDES = (".venv", "node_modules", ".gradle", "build", ".dart_tool", ".git", "__pycache__", "*.pyc", ".env", ".env.*")
MAX_BYTES = 64 * 1024 * 1024


def excluded(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in EXCLUDES)


def is_same_repo(path: Path, root: Path) -> bool:
    """True when `path` is `root`, inside `root`, or a git worktree sharing `root`'s git common dir."""
    p = path.resolve()
    r = root.resolve()
    if p == r or r in p.parents:
        return True
    if not p.exists() or not r.exists():
        return False
    try:
        ra = subprocess.run(["git", "-C", str(p), "rev-parse", "--git-common-dir"], capture_output=True, text=True, timeout=10)
        rb = subprocess.run(["git", "-C", str(r), "rev-parse", "--git-common-dir"], capture_output=True, text=True, timeout=10)
    except Exception:
        return False
    if ra.returncode == 0 and rb.returncode == 0 and ra.stdout.strip() and rb.stdout.strip():
        return (p / ra.stdout.strip()).resolve() == (r / rb.stdout.strip()).resolve()
    return False


def env_files(root: Path) -> list[Path]:
    """The .env* files a worker needs next to its code (never .env.example)."""
    if not root.is_dir():
        return []
    return [p for p in sorted(root.glob(".env*")) if p.is_file() and not p.is_symlink() and p.name != ".env.example"]


def _finish(buf: io.BytesIO) -> str:
    raw = buf.getvalue()
    if len(raw) > MAX_BYTES:
        raise ValueError(f"archive is {len(raw) // (1024 * 1024)} MB, over the {MAX_BYTES // (1024 * 1024)} MB limit")
    return base64.b64encode(raw).decode()


def pack_env(root: Path) -> str:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for p in env_files(root):
            tar.add(p, arcname=p.name, recursive=False)
    return _finish(buf)


def pack_tree(root: Path) -> str:
    """Everything under `root` but EXCLUDES (at any depth)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not excluded(d))
            base = Path(dirpath)
            for d in dirnames:
                tar.add(base / d, arcname=str((base / d).relative_to(root)), recursive=False)
            for f in sorted(filenames):
                if not excluded(f):
                    tar.add(base / f, arcname=str((base / f).relative_to(root)), recursive=False)
    return _finish(buf)


def _extract(b64: str, dest: Path) -> None:
    raw = base64.b64decode(b64)
    if len(raw) > MAX_BYTES:
        raise ValueError("archive over the size limit")
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        tar.extractall(dest, filter="data")   # refuses absolute paths, `..` and links leading outside dest


def _write_600(src: Path, dst: Path) -> None:
    """Copy `src` to `dst` through a temp file in the same folder, mode 600, replacing `dst` in one step."""
    tmp_dst = dst.with_name(f".{dst.name}.filesync.tmp")
    shutil.copyfile(src, tmp_dst)
    tmp_dst.chmod(0o600)
    tmp_dst.replace(dst)


def unpack_env(root: Path, b64: str) -> list[str]:
    """Write the packed .env* files into `root` (mode 600). Returns their names."""
    root.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        _extract(b64, Path(tmp))
        for p in sorted(Path(tmp).iterdir()):
            if not p.is_file() or p.is_symlink() or not p.name.startswith(".env") or p.name == ".env.example":
                continue
            _write_600(p, root / p.name)
            written.append(p.name)
    return written


def unpack_secrets(root: Path, b64: str) -> list[str]:
    """Write packed secret files (any depth: .env*, keys, credentials) into `root`, mode 600, nothing under a .git folder
    (.gitignore, .github/ and similar files are kept).
    Returns their relative paths. The same files gitsync's SSH copy sends (ticket c866354b)."""
    root.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        src = Path(tmp)
        _extract(b64, src)
        for p in sorted(src.rglob("*")):
            rel = p.relative_to(src)
            if not p.is_file() or p.is_symlink() or any(part == ".git" for part in rel.parts):
                continue
            dst = root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            _write_600(p, dst)
            written.append(rel.as_posix())
    return written


class GitCheckoutError(ValueError):
    """mirror_tree refused a folder that holds a git checkout (ticket 163d8705)."""


def is_git_checkout(root: Path) -> bool:
    """True when `root` or a folder above it (up to ~/dev) is a git checkout: a project folder can be a subfolder of one."""
    for p in (root, *root.parents):
        if (p / ".git").exists():
            return True
        if p.name == "dev":
            break
    return False


def mirror_tree(root: Path, b64: str) -> int:
    """Make `root` match the packed tree (like `rsync -a --delete` with EXCLUDES): files missing from the archive
    are removed, excluded names (.venv, node_modules, .env...) are left alone. Returns the number of files."""
    if is_git_checkout(root):
        raise GitCheckoutError(f"{root} is a git checkout: mirroring would delete tracked files and overwrite uncommitted work")
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        src = Path(tmp)
        _extract(b64, src)
        for dirpath, dirnames, filenames in os.walk(root, topdown=True):
            base = Path(dirpath)
            rel = base.relative_to(root)
            keep_dirs = []
            for d in dirnames:
                if excluded(d):
                    continue
                if not (src / rel / d).is_dir() or (base / d).is_symlink():
                    if (base / d).is_symlink():
                        (base / d).unlink()
                    else:
                        shutil.rmtree(base / d)
                    continue
                keep_dirs.append(d)
            dirnames[:] = keep_dirs
            for f in filenames:
                s = src / rel / f
                if not excluded(f) and not (s.is_file() or s.is_symlink()):
                    (base / f).unlink()
        count = 0
        for dirpath, _dirs, filenames in os.walk(src):
            rel = Path(dirpath).relative_to(src)
            (root / rel).mkdir(parents=True, exist_ok=True)
            for f in filenames:
                dst = root / rel / f
                if dst.is_dir() and not dst.is_symlink():
                    shutil.rmtree(dst)
                elif dst.is_symlink():
                    dst.unlink()
                shutil.copy2(Path(dirpath) / f, dst, follow_symlinks=False)
                count += 1
    return count
