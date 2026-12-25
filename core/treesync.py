"""File-tree helper for core/serverdocs.py (ticket 691e63e1): list, read and write a folder's files.

Standard library only, on purpose: the Mac sends this file's source over SSH and runs it there with
`python3 -c <source> <command> <root>`, so a server needs nothing installed and needn't be on the same Jarvis
commit. The Mac uses the same functions on its own side (the Google Drive folder).

Commands (root may start with ~):
  manifest <root>      prints {"exists": bool, "files": {relpath: [sha256, size, mtime]}}
  get <root>           stdin: JSON list of relpaths; stdout: tar.gz of those that exist
  apply <root>         stdin: tar.gz of files to write (+ optional DELETES member, a JSON list); prints counts
"""
import errno
import hashlib
import io
import json
import os
import stat
import sys
import tarfile
import tempfile

DELETES = ".jarvis-deletes.json"
SKIP_SUFFIXES = (".gdoc", ".gsheet", ".gslides", ".gform", ".gdraw", ".gmap", ".gsite", ".gjam", ".tmp", ".swp")
MAX_FILE = 20 * 1024 * 1024        # bigger files (videos, dumps) aren't docs: left where they are


def skipped(rel):
    """Hidden files (.DS_Store, Drive's own), Google-native shortcuts (.gdoc: only a link) and temp files."""
    parts = rel.split("/")
    return any(p.startswith(".") or p.startswith("~$") or p == "Icon\r" for p in parts) or rel.endswith(SKIP_SUFFIXES)


def safe_rel(rel):
    rel = rel.replace("\\", "/")
    parts = rel.split("/")
    if not rel or rel.startswith("/") or any(p in ("", ".", "..") for p in parts):
        return None
    return rel


def file_hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _under_dir(rel, dirs):
    return "" in dirs or rel in dirs or any(rel.startswith(d + "/") for d in dirs)


def manifest(root, cache=None, follow=False):
    """{"exists", "files": {rel: [sha256, size, mtime]}} (plus optional "unreadable" / "unreadable_dirs").
    cache: {rel: [size, mtime_ns, sha256]}, reused when the size and mtime still match and updated in place
    (Drive files are only hashed again when they change). Files/dirs that fail with OSError (e.g. cloud-only
    Drive files that cannot be hydrated) are reported separately so callers do not treat them as deletions."""
    root = os.path.expanduser(root)
    if not os.path.isdir(root):
        return {"exists": False, "files": {}}
    files = {}
    unreadable = []
    unreadable_dirs = []

    def on_err(err):
        if getattr(err, "errno", None) in (errno.ENOENT, errno.ENOTDIR):
            return
        fname = getattr(err, "filename", None)
        if not fname:
            unreadable_dirs.append("")
            return
        rel_dir = os.path.relpath(fname, root).replace(os.sep, "/")
        if rel_dir == ".":
            unreadable_dirs.append("")
        elif not skipped(rel_dir):
            unreadable_dirs.append(rel_dir)

    for dirpath, dirnames, filenames in os.walk(root, followlinks=follow, onerror=on_err):   # follow: skills can be symlinked
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if skipped(rel):
                continue
            try:
                lst = os.lstat(full)
            except OSError as e:
                if e.errno not in (errno.ENOENT, errno.ENOTDIR):
                    unreadable.append(rel)
                continue
            if stat.S_ISDIR(lst.st_mode):
                # os.walk places an entry in filenames when entry.is_dir() raises OSError
                unreadable_dirs.append(rel)
                continue
            if stat.S_ISLNK(lst.st_mode):
                if not follow:
                    continue
                try:
                    st = os.stat(full)
                except OSError as e:
                    if e.errno not in (errno.ENOENT, errno.ENOTDIR):
                        unreadable.append(rel)
                    continue
            else:
                st = lst
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE:
                continue
            try:
                hit = (cache or {}).get(rel)
                if hit and hit[0] == st.st_size and hit[1] == st.st_mtime_ns:
                    digest = hit[2]
                else:
                    digest = file_hash(full)
                    if cache is not None:
                        cache[rel] = [st.st_size, st.st_mtime_ns, digest]
            except OSError:
                unreadable.append(rel)
                continue                    # vanished or unreadable right now: next round sees it
            files[rel] = [digest, st.st_size, int(st.st_mtime)]
    if cache is not None:
        bad = set(unreadable)
        bad_dirs = set(unreadable_dirs)
        for rel in [r for r in cache if r not in files and r not in bad and not _under_dir(r, bad_dirs)]:
            del cache[rel]
    out = {"exists": True, "files": files}
    if unreadable:
        out["unreadable"] = unreadable
    if unreadable_dirs:
        out["unreadable_dirs"] = unreadable_dirs
    return out


def pack(root, rels, extra=None, deletes=None):
    """tar.gz of root's files `rels` (missing ones skipped) plus extra {rel: (bytes, mtime)} and a deletes list."""
    root = os.path.expanduser(root)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=6) as tar:
        for rel in rels:
            full = os.path.join(root, rel)
            if safe_rel(rel) and os.path.isfile(full):
                tar.add(full, arcname=rel, recursive=False)
        for rel, (data, mtime) in (extra or {}).items():
            ti = tarfile.TarInfo(rel)
            ti.size, ti.mtime, ti.mode = len(data), int(mtime), 0o644
            tar.addfile(ti, io.BytesIO(data))
        if deletes:
            data = json.dumps(sorted(deletes)).encode()
            ti = tarfile.TarInfo(DELETES)
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def write_file(root, rel, data, mtime=None):
    """Write atomically (temp file + rename, so a reader never sees half a file) and keep the source's mtime."""
    full = os.path.join(root, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(full), prefix=".jarvis-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if mtime:
            os.utime(tmp, (mtime, mtime))
        os.replace(tmp, full)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def delete_file(root, rel):
    root = os.path.normpath(os.path.expanduser(root))
    full = os.path.join(root, rel)
    if not os.path.isfile(full):
        return False
    os.unlink(full)
    parent = os.path.dirname(full)
    while parent != root and os.path.isdir(parent) and not os.listdir(parent):
        os.rmdir(parent)            # only folders the deletion left empty
        parent = os.path.dirname(parent)
    return True


def apply(root, blob):
    root = os.path.expanduser(root)
    os.makedirs(root, exist_ok=True)
    written = deleted = 0
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        for m in tar.getmembers():
            if not m.isfile():
                continue
            data = tar.extractfile(m).read()
            if m.name == DELETES:
                for rel in json.loads(data.decode()):
                    if safe_rel(rel) and delete_file(root, rel):
                        deleted += 1
                continue
            rel = safe_rel(m.name)
            if rel:
                write_file(root, rel, data, m.mtime)
                written += 1
    return {"written": written, "deleted": deleted}


def main(argv):
    cmd, root = argv[0], argv[1]
    if cmd == "manifest":
        sys.stdout.write(json.dumps(manifest(root)))
    elif cmd == "get":
        rels = json.loads(sys.stdin.buffer.read().decode() or "[]")
        sys.stdout.buffer.write(pack(root, rels))
    elif cmd == "apply":
        sys.stdout.write(json.dumps(apply(root, sys.stdin.buffer.read())))
    else:
        raise SystemExit(f"unknown command {cmd}")


if __name__ == "__main__":
    main(sys.argv[1:])
