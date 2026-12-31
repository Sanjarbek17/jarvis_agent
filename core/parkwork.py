"""Save what a stopped worker left uncommitted in a project's main checkout (ticket b874cfda).

The first worker on a project runs in the main checkout (the others get a worktree). When that worker is stopped or
its ticket dropped half-way, its edits stay in the main checkout and every later merge into dev is refused ("local
changes would be overwritten"): ticket 331f526e left four files there and blocked 234983b5, 2fca2fc3 and 93127c78.
A worktree is kept when dirty; the main checkout needs the same care: commit the edits on their own branch and give the
checkout back clean, on dev. Nothing is discarded, and nothing goes into dev.
"""
from __future__ import annotations

import subprocess
from pathlib import Path


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=120)


def park_unfinished(repo: Path, ref: str) -> str:
    """Commit uncommitted edits in `repo` to branch ticket-<ref>-unfinished and switch back to dev.
    Returns a note for the ticket ('' = nothing to park)."""
    repo = Path(repo)
    st = _git(repo, "status", "--porcelain")
    if st.returncode != 0 or not st.stdout.strip():
        return ""
    gd = Path(_git(repo, "rev-parse", "--absolute-git-dir").stdout.strip() or ".")
    if any((gd / m).exists() for m in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD")):
        return f"{repo} has uncommitted edits in the middle of a merge or rebase: left as they are"
    branch = f"ticket-{ref}-unfinished"
    orig = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    base, n = branch, 1
    while _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0:
        n += 1
        branch = f"{base}-{n}"
    r = _git(repo, "checkout", "-b", branch)
    if r.returncode != 0:
        return f"{repo} has uncommitted edits that could not be parked: {r.stderr.strip()[:120]}"
    _git(repo, "add", "-A")
    c = _git(repo, "-c", "user.name=Jarvis", "-c", "user.email=jarvis@localhost", "commit", "-q", "-m",
             f"Park unfinished work of stopped ticket {ref} (ticket {ref})")
    if c.returncode != 0:
        _git(repo, "reset", "-q")             # unstage what `add -A` staged: the edits are as they were
        _git(repo, "checkout", orig)
        _git(repo, "branch", "-D", branch)
        return f"{repo} has uncommitted edits that could not be parked: {c.stderr.strip()[:120]}"
    back = "dev" if _git(repo, "rev-parse", "--verify", "--quiet", "refs/heads/dev").returncode == 0 else orig
    sw = _git(repo, "checkout", "-q", back)
    if sw.returncode != 0:                    # e.g. dev is checked out in another worktree
        now = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or branch
        return (f"unfinished edits of {repo} saved on branch {branch}, but the checkout could not go back on {back} "
                f"and is on {now}: {sw.stderr.strip()[:120]}")
    return f"unfinished edits of {repo} saved on branch {branch}; checkout is back on {back}"
