"""Automatic private GitHub repo creation, .gitignore secret guards, and dev/secret sync across nodes.

When a project folder in ~/dev has no GitHub remote yet (local-only):
1. Initialize git (if needed) with `main` and `dev` branches.
2. Ensure `.gitignore` excludes `.env`, `.env.*` (keeping `.env.example`/`.sample`/`.template`),
   keys, keystores, credentials, and session files; untrack any mistakenly tracked secret files.
3. Scan tracked files for high-confidence secret shapes before pushing.
4. Create a private GitHub repo (under the matching org or `Sanjarbek17`) and push `main` and `dev`.
5. Sync the `dev` branch via GitHub across Mac, Andijon, and Namangan, and copy `.env`/secret
   files over SSH separately (never committed to git).
"""
import asyncio
import contextlib
import io
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

from .config import DEV, HERE, IS_MAC, NODE_NAME, PROJECTS, node_ssh_host, reload_projects, remote_hosts

log = logging.getLogger("jarvis.gitsync")

DEFAULT_GITHUB_OWNER = "Sanjarbek17"
REMOTE_NODES = ("andijon", "namangan")
MAX_SECRET_SCAN_BYTES = 512 * 1024
MAX_SECRET_SYNC_BYTES = 5 * 1024 * 1024

REQUIRED_GITIGNORE_LINES = (
    ".env",
    ".env.*",
    "!.env.example",
    "!.env.sample",
    "!.env.template",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "key.properties",
    "credentials.json",
    "client_secret*.json",
    "service-account*.json",
    "*.session",
    "*.session-journal",
    "*.session-wal",
    "*.session-shm",
    ".DS_Store",
    "__pycache__/",
    ".venv/",
)

TEMPLATE_SUFFIXES = (".example", ".sample", ".template")
SKIP_WALK_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".gradle",
    "build",
    "dist",
    ".dart_tool",
    ".worktrees",
    "frames",
    "chrome-profile",
    "data",
    "var",
}
SECRET_FILE_RE = re.compile(
    r"^(?:credentials\.json|client_secret.*\.json|service-account.*\.json|key\.properties)$",
    re.I,
)
SECRET_EXTS = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".session",
    ".session-journal",
    ".session-wal",
    ".session-shm",
)
SECRET_SHAPES = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|sk-ant-[\w-]{10,}|AKIA[0-9A-Z]{16}"
    r"|AIza[\w-]{30,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
GITHUB_URL_RE = re.compile(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", re.I)


def auto_enabled() -> bool:
    """True in normal runtime; disabled in pytest unless JARVIS_AUTO_GITSYNC=1."""
    flag = os.environ.get("JARVIS_AUTO_GITSYNC", "").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    if flag in ("1", "true", "yes", "on"):
        return True
    return not os.environ.get("PYTEST_CURRENT_TEST")


def target_nodes() -> tuple[str, ...]:
    """Remote cluster nodes to sync to (everything except the current host)."""
    nodes = remote_hosts() if REMOTE_NODES == ("andijon", "namangan") else REMOTE_NODES
    return tuple(n for n in nodes if n != NODE_NAME)


def _gh_bin() -> str:
    return shutil.which("gh") or "/opt/homebrew/bin/gh"


def _git_env() -> dict[str, str]:
    gh = _gh_bin()
    return {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "4",
        "GIT_CONFIG_KEY_0": "url.https://github.com/.insteadOf",
        "GIT_CONFIG_VALUE_0": "git@github.com:",
        "GIT_CONFIG_KEY_1": "credential.https://github.com.helper",
        "GIT_CONFIG_VALUE_1": "",
        "GIT_CONFIG_KEY_2": "credential.https://github.com.helper",
        "GIT_CONFIG_VALUE_2": f"!{gh} auth git-credential",
        "GIT_CONFIG_KEY_3": "http.postBuffer",
        "GIT_CONFIG_VALUE_3": "524288000",
    }


def _git(repo: Path, *args: str, timeout: int = 120, use_auth: bool = False) -> subprocess.CompletedProcess:
    env = _git_env() if use_auth else {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def _gh(*args: str, cwd: Path | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        [_gh_bin(), *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def git_root(folder: Path) -> Path | None:
    if not folder.exists():
        return None
    try:
        r = _git(folder, "rev-parse", "--show-toplevel", timeout=15)
    except Exception:
        return None
    return Path(r.stdout.strip()).resolve() if r.returncode == 0 and r.stdout.strip() else None


def is_secret_filename(path_or_name: str) -> bool:
    """True for .env / secret / key / session files that must stay out of git."""
    name = Path(path_or_name).name
    if name == ".env":
        return True
    if name.startswith(".env.") and not name.endswith(TEMPLATE_SUFFIXES):
        return True
    if SECRET_FILE_RE.match(name):
        return True
    low = name.lower()
    return any(low.endswith(ext) for ext in SECRET_EXTS)


def ensure_gitignore(repo: Path) -> bool:
    """Ensure `repo/.gitignore` excludes .env and secret files. Returns True if modified."""
    gi = repo / ".gitignore"
    existing_text = gi.read_text(errors="replace") if gi.exists() else ""
    raw_lines = existing_text.splitlines()
    stripped = [line.strip() for line in raw_lines]
    existing_set = {line for line in stripped if line and not line.startswith("#")}

    # If .env.* is being newly added (or appeared after an earlier negation), place negations after it.
    last_env_glob = max((i for i, s in enumerate(stripped) if s == ".env.*"), default=-1)
    negations = {"!.env.example", "!.env.sample", "!.env.template"}

    missing: list[str] = []
    for pat in REQUIRED_GITIGNORE_LINES:
        if pat in negations:
            # Ensure template negations appear after the last `.env.*` entry.
            neg_idx = max((i for i, s in enumerate(stripped) if s == pat), default=-1)
            if neg_idx == -1 or (last_env_glob != -1 and neg_idx < last_env_glob):
                missing.append(pat)
        elif pat not in existing_set:
            missing.append(pat)

    if not missing:
        return False

    body = existing_text.rstrip("\n")
    addition = "# Jarvis auto-sync secret exclusions\n" + "\n".join(missing) + "\n"
    new_text = f"{body}\n\n{addition}" if body else addition
    gi.write_text(new_text)
    return True


def untrack_secret_files(repo: Path) -> list[str]:
    """Remove any tracked .env / key / session files from git index without deleting them on disk."""
    r = _git(repo, "ls-files", "-z", timeout=30)
    if r.returncode != 0:
        return []
    tracked = [p for p in r.stdout.split("\0") if p]
    hits = [p for p in tracked if is_secret_filename(p)]
    if not hits:
        return []
    rm = _git(repo, "rm", "--cached", "--quiet", "--", *hits, timeout=30)
    if rm.returncode != 0:
        log.warning("git rm --cached failed in %s: %s", repo, rm.stderr.strip())
        return []
    return hits


def scan_tracked_secrets(repo: Path) -> list[tuple[str, str]]:
    """Scan tracked text files for high-confidence hardcoded secret tokens or private keys."""
    r = _git(repo, "ls-files", "-z", timeout=30)
    if r.returncode != 0:
        return []
    hits: list[tuple[str, str]] = []
    for rel in r.stdout.split("\0"):
        if not rel or rel.endswith(TEMPLATE_SUFFIXES):
            continue
        fp = repo / rel
        if not fp.is_file():
            continue
        try:
            if fp.stat().st_size > MAX_SECRET_SCAN_BYTES:
                continue
            text = fp.read_text(errors="ignore")
        except OSError:
            continue
        if m := SECRET_SHAPES.search(text):
            hits.append((rel, m.group(0)[:12] + "..."))
    return hits


def _remotes_map(repo: Path) -> dict[str, str]:
    r = _git(repo, "remote", "-v", timeout=15)
    if r.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] not in out:
            out[parts[0]] = parts[1]
    return out


def github_remote_url(repo: Path) -> str:
    """Return the repo's GitHub remote URL (preferring `origin`), or '' if none."""
    remotes = _remotes_map(repo)
    origin = remotes.get("origin", "")
    if "github.com" in origin.lower():
        return origin
    for url in remotes.values():
        if "github.com" in url.lower():
            return url
    return ""


def has_any_remote(repo: Path) -> bool:
    return bool(_remotes_map(repo))


def parse_github_slug(url: str) -> str:
    m = GITHUB_URL_RE.search(url.strip())
    return f"{m.group(1)}/{m.group(2)}" if m else ""


def sanitize_repo_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name.strip()).strip("-.")
    return cleaned or "project"


def infer_github_owner(project: str = "", repo: Path | None = None, projects: dict | None = None) -> str:
    """Determine GitHub owner/org for a project: explicit config > sibling repo org > DEFAULT_GITHUB_OWNER."""
    if projects is None:
        reload_projects()
        projects = PROJECTS
    cfg = projects.get(project, {}) if project else {}
    if explicit := (cfg.get("github_owner") or (cfg.get("github") or {}).get("owner") or "").strip():
        return explicit

    sibling_owners: set[str] = set()
    for f in cfg.get("folders", []):
        sib = git_root(DEV / f)
        if sib and sib != repo:
            url = github_remote_url(sib)
            if slug := parse_github_slug(url):
                sibling_owners.add(slug.split("/", 1)[0])
    if len(sibling_owners) == 1:
        return next(iter(sibling_owners))

    return os.environ.get("JARVIS_GITHUB_OWNER", "").strip() or DEFAULT_GITHUB_OWNER


def _branch_exists(repo: Path, branch: str) -> bool:
    return _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", timeout=10).returncode == 0


def _ensure_git_identity(repo: Path) -> None:
    for key, default in (("user.name", DEFAULT_GITHUB_OWNER), ("user.email", "sanjarsaidov173@gmail.com")):
        r = _git(repo, "config", "--get", key, timeout=10)
        if r.returncode != 0 or not r.stdout.strip():
            _git(repo, "config", key, default, timeout=10)


def ensure_git_repo(folder: Path) -> tuple[Path, list[str]]:
    """Ensure `folder` is inside a git repo with secret .gitignore rules and `main` + `dev` branches."""
    notes: list[str] = []
    root = git_root(folder)
    if root is None:
        root = folder.resolve()
        root.mkdir(parents=True, exist_ok=True)
        init = _git(root, "init", "-b", "main", timeout=30)
        if init.returncode != 0:
            _git(root, "init", timeout=30)
            _git(root, "checkout", "-b", "main", timeout=15)
        notes.append("initialized git repo")

    _ensure_git_identity(root)
    gi_changed = ensure_gitignore(root)
    if gi_changed:
        notes.append("updated .gitignore")
    untracked = untrack_secret_files(root)
    if untracked:
        notes.append(f"untracked secret files: {', '.join(untracked)}")

    has_head = _git(root, "rev-parse", "--verify", "--quiet", "HEAD", timeout=10).returncode == 0
    if not has_head:
        _git(root, "add", "-A", timeout=60)
        diff = _git(root, "diff", "--cached", "--quiet", timeout=15)
        args = ["commit", "-q", "-m", "Initial commit"]
        if diff.returncode == 0:
            args.append("--allow-empty")
        c = _git(root, *args, timeout=60)
        if c.returncode != 0:
            raise RuntimeError(f"initial commit failed in {root}: {c.stderr.strip()[:200]}")
        notes.append("created initial commit")
    elif gi_changed or untracked:
        if gi_changed:
            _git(root, "add", "--", ".gitignore", timeout=15)
        staged = _git(root, "diff", "--cached", "--name-only", timeout=15).stdout.splitlines()
        if staged:
            paths = list(dict.fromkeys(([".gitignore"] if gi_changed else []) + untracked))
            c = _git(root, "commit", "-q", "-m", "chore: exclude .env and secrets from git", "--", *paths, timeout=30)
            if c.returncode != 0:
                log.warning("commit .gitignore in %s failed: %s", root, c.stderr.strip()[:200])

    if not _branch_exists(root, "main"):
        base = "master" if _branch_exists(root, "master") else "HEAD"
        _git(root, "branch", "main", base, timeout=15)
        notes.append(f"created main from {base}")

    if not _branch_exists(root, "dev"):
        base = "main" if _branch_exists(root, "main") else "HEAD"
        _git(root, "branch", "dev", base, timeout=15)
        notes.append(f"created dev from {base}")

    return root, notes


def _repo_exists_on_github(slug: str) -> dict | None:
    r = _gh("repo", "view", slug, "--json", "name,isPrivate,url", timeout=30)
    if r.returncode != 0:
        return None
    with contextlib.suppress(json.JSONDecodeError):
        return json.loads(r.stdout)
    return {"name": slug.split("/", 1)[-1]}


def _remote_can_ff_or_empty(repo: Path, url: str) -> bool:
    """True if remote `url` has no commits or all of its main/dev heads are ancestors of local main/dev."""
    ls = _git(repo, "ls-remote", "--heads", url, timeout=30, use_auth=True)
    if ls.returncode != 0 or not ls.stdout.strip():
        return ls.returncode == 0
    for branch in ("main", "dev"):
        if not _branch_exists(repo, branch):
            continue
        f = _git(repo, "fetch", "--no-tags", url, f"refs/heads/{branch}", timeout=60, use_auth=True)
        if f.returncode == 0:
            anc = _git(repo, "merge-base", "--is-ancestor", "FETCH_HEAD", f"refs/heads/{branch}", timeout=15)
            if anc.returncode != 0:
                return False
    return True


def _pick_target_slug(repo: Path, owner: str, base_name: str, project: str) -> tuple[str, str]:
    """Return (slug, status) where status is 'create' or 'link_existing'."""
    candidates = [f"{owner}/{base_name}"]
    if project:
        proj_slug = sanitize_repo_name(project.lower())
        if proj_slug != base_name.lower():
            candidates.append(f"{owner}/{proj_slug}-{base_name}")
    candidates.append(f"{owner}/{base_name}-repo")

    for cand in candidates:
        existing = _repo_exists_on_github(cand)
        if existing is None:
            return cand, "create"
        url = f"https://github.com/{cand}.git"
        if _remote_can_ff_or_empty(repo, url):
            return cand, "link_existing"
    raise RuntimeError(f"All candidate GitHub repos already exist with diverged history: {', '.join(candidates)}")


def _git_push(repo: Path, *args: str, timeout: int = 180) -> subprocess.CompletedProcess:
    for attempt in (0, 1):
        pr = _git(repo, "push", *args, timeout=timeout, use_auth=True)
        if pr.returncode == 0 or attempt == 1:
            return pr
        time.sleep(2)
    return pr


def ensure_private_github_repo(
    folder: Path,
    project: str = "",
    owner: str = "",
    repo_name: str = "",
    push: bool = True,
    projects: dict | None = None,
    dry_run: bool = False,
) -> dict:
    """Ensure a local-only project folder has a private GitHub repo, safe .gitignore, and pushed main/dev."""
    if projects is None:
        reload_projects()
        projects = PROJECTS
    cfg = projects.get(project, {}) if project else {}
    if cfg.get("auto_github") is False:
        return {"ok": True, "action": "skipped_opt_out", "repo": folder, "remote": "", "slug": "", "pushed": []}

    root = git_root(folder) or folder.resolve()
    if existing_url := github_remote_url(root):
        return {
            "ok": True,
            "action": "existing",
            "repo": root,
            "remote": existing_url,
            "slug": parse_github_slug(existing_url),
            "pushed": [],
        }

    if has_any_remote(root):
        return {
            "ok": True,
            "action": "skipped_non_github_remote",
            "repo": root,
            "remote": "",
            "slug": "",
            "pushed": [],
        }

    owner = owner or infer_github_owner(project, root, projects)
    base_name = sanitize_repo_name(repo_name or root.name)
    if dry_run:
        return {
            "ok": True,
            "action": "would_create",
            "repo": root,
            "remote": f"https://github.com/{owner}/{base_name}.git",
            "slug": f"{owner}/{base_name}",
            "pushed": [],
        }

    root, notes = ensure_git_repo(folder)
    secrets = scan_tracked_secrets(root)
    if secrets:
        return {
            "ok": False,
            "action": "blocked_secrets",
            "repo": root,
            "remote": "",
            "slug": "",
            "secrets": secrets,
            "notes": notes,
            "pushed": [],
        }

    slug, mode = _pick_target_slug(root, owner, base_name, project)
    remote_url = f"https://github.com/{slug}.git"

    if mode == "create":
        cr = _gh("repo", "create", slug, "--private", cwd=root, timeout=60)
        if cr.returncode != 0:
            raise RuntimeError(f"gh repo create {slug} failed: {(cr.stderr or cr.stdout).strip()[:250]}")
        action = "created"
    else:
        action = "linked"

    if "origin" not in _remotes_map(root):
        ar = _git(root, "remote", "add", "origin", remote_url, timeout=15)
        if ar.returncode != 0:
            raise RuntimeError(f"git remote add origin failed in {root}: {ar.stderr.strip()[:200]}")

    pushed: list[str] = []
    if push:
        for branch in ("main", "dev"):
            if _branch_exists(root, branch):
                pr = _git_push(root, "-u", "origin", branch, timeout=180)
                if pr.returncode != 0:
                    raise RuntimeError(f"git push origin {branch} failed in {root}: {pr.stderr.strip()[:250]}")
                pushed.append(branch)

    return {
        "ok": True,
        "action": action,
        "repo": root,
        "remote": remote_url,
        "slug": slug,
        "pushed": pushed,
        "notes": notes,
    }


def _other_dev_worktrees(repo: Path) -> list[Path]:
    """Other worktrees of this repo that have `dev` checked out."""
    out = _git(repo, "worktree", "list", "--porcelain", timeout=10).stdout
    me = repo.resolve()
    found: list[Path] = []
    path = None
    for line in out.splitlines() + [""]:
        if line.startswith("worktree "):
            path = Path(line[9:])
        elif line == "branch refs/heads/dev" and path and path.resolve() != me and path.exists():
            found.append(path)
    return found


def sync_dev_local(repo: Path) -> dict:
    """Sync local `dev` branch with `origin/dev` cleanly (push if ahead, ff-pull if behind, never force)."""
    url = github_remote_url(repo)
    if not url:
        return {"status": "no_github_remote"}
    if not _branch_exists(repo, "dev"):
        return {"status": "no_dev_branch"}

    fr = _git(repo, "fetch", "origin", "--prune", timeout=120, use_auth=True)
    if fr.returncode != 0:
        return {"status": "fetch_failed", "error": fr.stderr.strip()[:200]}

    if _branch_exists(repo, "main"):
        has_remote_main = _git(repo, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main", timeout=10).returncode == 0
        if not has_remote_main:
            _git_push(repo, "-u", "origin", "main", timeout=180)

    has_remote_dev = _git(repo, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/dev", timeout=10).returncode == 0
    if not has_remote_dev:
        pr = _git_push(repo, "-u", "origin", "dev", timeout=180)
        return {"status": "pushed_new_dev" if pr.returncode == 0 else "push_failed", "error": pr.stderr.strip()[:200]}

    local_sha = _git(repo, "rev-parse", "refs/heads/dev", timeout=10).stdout.strip()
    remote_sha = _git(repo, "rev-parse", "refs/remotes/origin/dev", timeout=10).stdout.strip()
    if local_sha == remote_sha:
        return {"status": "up_to_date"}

    remote_behind = _git(repo, "merge-base", "--is-ancestor", "refs/remotes/origin/dev", "refs/heads/dev", timeout=10).returncode == 0
    if remote_behind:
        pr = _git_push(repo, "origin", "dev", timeout=180)
        return {"status": "pushed" if pr.returncode == 0 else "push_failed", "error": pr.stderr.strip()[:200]}

    local_behind = _git(repo, "merge-base", "--is-ancestor", "refs/heads/dev", "refs/remotes/origin/dev", timeout=10).returncode == 0
    if local_behind:
        cur = _git(repo, "branch", "--show-current", timeout=10).stdout.strip()
        if cur == "dev":
            # only changes to tracked files block it: untracked ones (the Mac checkout's stray *.db) can't be lost,
            # since an ff-only merge refuses to overwrite them (ticket d84d61dd)
            # `dev` is one ref shared by every worktree of the repo: moving it under another worktree that has
            # `dev` checked out leaves that one's files and index at the old commit, which then shows up as staged
            # reversals of everything that was merged (ticket ffd44525). So bring those worktrees along first.
            others = _other_dev_worktrees(repo)
            for wt in [repo, *others]:
                if _git(wt, "status", "--porcelain", "--untracked-files=no", timeout=15).stdout.strip():
                    return {"status": "dirty_skipped"}
            for wt in others:
                rt = _git(wt, "read-tree", "-m", "-u", local_sha, remote_sha, timeout=60)
                if rt.returncode != 0:
                    return {"status": "pull_failed", "error": rt.stderr.strip()[:200]}
            mr = _git(repo, "merge", "--ff-only", "origin/dev", timeout=30)
            return {"status": "pulled" if mr.returncode == 0 else "pull_failed", "error": mr.stderr.strip()[:200]}
        br = _git(repo, "branch", "-f", "dev", "origin/dev", timeout=15)
        return {"status": "fast_forwarded" if br.returncode == 0 else "ff_failed", "error": br.stderr.strip()[:200]}

    return {"status": "diverged"}


def git_busy(repo: Path) -> bool:
    """A merge, rebase or other git command is half done: the files on disk aren't a finished commit yet."""
    r = _git(repo, "rev-parse", "--absolute-git-dir", timeout=10)
    gitdir = Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else repo / ".git"
    return any((gitdir / n).exists() for n in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
                                                "rebase-merge", "rebase-apply", "index.lock"))


def follow_dev(repo: Path) -> str:
    """Bring a checkout that sits on a clean, finished `dev` up to origin/dev (sync_dev_local: ff-only, never forced).
    Returns its status ('pulled', 'up_to_date', 'dirty_skipped', 'diverged'...) or why it didn't try: a worker
    using the checkout on its own branch ('not_on_dev') or in the middle of a merge ('git_busy') is left alone."""
    if _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", timeout=10).stdout.strip() != "dev":
        return "not_on_dev"
    if git_busy(repo):
        return "git_busy"
    return sync_dev_local(repo).get("status", "")


def follow_dev_folders(folders: list[str]) -> dict[str, str]:
    """follow_dev for each git repo holding one of these folders (relative to ~/dev): {folder: status}."""
    out: dict[str, str] = {}
    seen: set[Path] = set()
    dev = DEV.resolve()
    for rel in folders:
        folder = (DEV / str(rel)).resolve()
        if folder != dev and dev not in folder.parents or not folder.exists():
            continue                                   # only folders inside ~/dev, and only ones this node has
        root = git_root(folder)
        if root is None or root in seen:
            continue
        seen.add(root)
        try:
            out[str(rel)] = follow_dev(root)
        except Exception as e:
            out[str(rel)] = f"error: {type(e).__name__}: {str(e)[:150]}"
    return out


def project_folders(project: str) -> list[str]:
    reload_projects()
    return [str(f) for f in PROJECTS.get(project, {}).get("folders", [])]


def follow_dev_all() -> dict[str, str]:
    """follow_dev for every configured project's repos on this node (the Mac's catch-up when its link connects)."""
    reload_projects()
    return follow_dev_folders([f for cfg in PROJECTS.values() for f in cfg.get("folders", [])])


async def tell_mac_to_follow(project: str, folders: list[str] | None = None) -> dict | None:
    """On a server, after it synced a finished ticket's `dev`: have the Mac's checkouts of the project follow it too.
    The servers can't SSH to the Mac, so this goes as a Mac-link job (core/macjobs.py `follow_dev`). None when this
    is the Mac or the Mac isn't linked; it catches up by itself when its link connects (ticket 3e3f28dd)."""
    if IS_MAC:
        return None
    from . import maclink
    if not await maclink.available(fresh=True):
        log.info("gitsync: the Mac isn't linked; it catches up on %s when it connects", project)
        return None
    if folders is None:
        folders = project_folders(project)
    if not folders:
        return None
    res = await maclink.call("follow_dev", timeout=200, project=project, folders=folders)
    if res.get("ok"):
        log.info("gitsync: the Mac followed dev for %s: %s", project, res.get("repos"))
    else:
        log.warning("gitsync: the Mac couldn't follow dev for %s: %s", project, res.get("error"))
    return res


def _is_same_git_repo(a: Path, b: Path) -> bool:
    if a.resolve() == b.resolve():
        return True
    ra = _git(a, "rev-parse", "--git-common-dir", timeout=10)
    rb = _git(b, "rev-parse", "--git-common-dir", timeout=10)
    if ra.returncode == 0 and rb.returncode == 0:
        pa = (a / ra.stdout.strip()).resolve()
        pb = (b / rb.stdout.strip()).resolve()
        return pa == pb
    return False


def discover_secret_files(repo: Path) -> list[Path]:
    """Return relative paths of untracked .env / key / credential files to sync over SSH."""
    if _is_same_git_repo(repo, HERE):
        # Jarvis's own .env holds host-specific JARVIS_NODE_NAME / JARVIS_SESSION_NAME.
        return []
    found: list[Path] = []
    for root_dir, dirs, files in os.walk(repo):
        dirs[:] = sorted(
            d for d in dirs if d not in SKIP_WALK_DIRS and not d.endswith("-chrome") and not d.startswith(".git")
        )
        for fname in sorted(files):
            if not is_secret_filename(fname):
                continue
            fp = Path(root_dir) / fname
            try:
                if fp.is_symlink() or not fp.is_file() or fp.stat().st_size > MAX_SECRET_SYNC_BYTES:
                    continue
            except OSError:
                continue
            found.append(fp.relative_to(repo))
    return found


def pack_secrets_tar(repo: Path, files: list[Path]) -> bytes:
    """Pack secret files into an in-memory tar.gz with 0600 permissions."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=3) as tar:
        for rel in files:
            src = repo / rel
            data = src.read_bytes()
            ti = tarfile.TarInfo(rel.as_posix())
            ti.size = len(data)
            ti.mode = 0o600
            ti.mtime = int(src.stat().st_mtime)
            tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def _ssh_run(
    host: str,
    script: str,
    args: list[str] | None = None,
    *,
    input_bytes: bytes | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess:
    ssh_host = node_ssh_host(host)
    cmd = [
        "ssh",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "BatchMode=yes",
        ssh_host,
        "bash",
        "-s",
        "--",
        *(shlex.quote(a) for a in (args or [])),
    ]
    payload = script.encode() + (b"\n" if input_bytes is None else b"")
    if input_bytes is not None:
        # When streaming binary tar on stdin, pass script inline via -c instead of -s
        cmd = ["ssh", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes", ssh_host, script]
        payload = input_bytes
    for attempt in (0, 1):
        r = subprocess.run(cmd, input=payload, capture_output=True, timeout=timeout)
        if r.returncode != 255 or attempt == 1:
            return r
    return r


def _https_github_url(url: str) -> str:
    if slug := parse_github_slug(url):
        return f"https://github.com/{slug}.git"
    return url


def sync_repo_on_ssh_host(host: str, rel_path: str, remote_url: str, branch: str = "dev") -> dict:
    """Clone or fetch + fast-forward `branch` (usually `dev`) for a repo on `host` over SSH."""
    url = _https_github_url(remote_url)
    script = """set -euo pipefail
url="$1"
rel="$2"
branch="$3"
target="$HOME/dev/$rel"
if [ ! -e "$target/.git" ]; then
    if [ -d "$target" ] && [ -n "$(ls -A "$target" 2>/dev/null)" ]; then
        echo "EXISTS_NON_GIT"
        exit 0
    fi
    mkdir -p "$(dirname "$target")"
    git clone -q "$url" "$target"
fi
git -C "$target" fetch origin --prune -q
pick="$branch"
if ! git -C "$target" rev-parse --verify --quiet "refs/remotes/origin/$pick" >/dev/null; then
    if git -C "$target" rev-parse --verify --quiet "refs/remotes/origin/main" >/dev/null; then
        pick="main"
    elif git -C "$target" rev-parse --verify --quiet "refs/remotes/origin/master" >/dev/null; then
        pick="master"
    else
        echo "NO_REMOTE_BRANCH"
        exit 0
    fi
fi
if [ -n "$(git -C "$target" status --porcelain)" ]; then
    echo "DIRTY_SKIPPED $pick"
    exit 0
fi
if git -C "$target" rev-parse --verify --quiet "refs/heads/$pick" >/dev/null; then
    git -C "$target" checkout -q "$pick"
else
    git -C "$target" checkout -q -b "$pick" "origin/$pick"
fi
git -C "$target" merge --ff-only -q "origin/$pick"
sha=$(git -C "$target" rev-parse --short HEAD)
echo "OK $pick $sha"
"""
    r = _ssh_run(host, script, [url, rel_path, branch], timeout=240)
    out = r.stdout.decode(errors="replace").strip()
    err = r.stderr.decode(errors="replace").strip()
    if r.returncode != 0:
        return {"ok": False, "status": "ssh_error", "detail": (err or out)[:200]}
    return {"ok": True, "status": out or "OK"}


def follow_dev_on_node_agent(host: str, rel_path: str) -> dict | None:
    """Fall back to a node's HTTPS `/cluster/follow_dev` when Headscale blocks SSH between servers."""
    from . import cluster
    if not cluster.cluster_token():
        return None
    url = cluster.node_urls().get(host)
    if not url:
        return None
    try:
        import httpx
        r = httpx.post(
            f"{url}/cluster/follow_dev",
            json={"folders": [rel_path]},
            headers=cluster.auth_headers(),
            timeout=30.0,
        )
        r.raise_for_status()
        data = r.json()
        repos = data.get("repos") or {}
        return {"ok": True, "status": f"agent:{repos.get(rel_path, 'ok')}", "via": "node_agent",
                "restart_scheduled": bool(data.get("restart_scheduled"))}
    except Exception as e:
        return {"ok": False, "status": "agent_error", "detail": f"{type(e).__name__}: {e}"[:200]}


def sync_secrets_to_node_agent(host: str, rel_path: str, blob: bytes, count: int) -> dict:
    """Send packed secret files through the node's HTTPS API, for when SSH between the two servers is blocked."""
    from . import cluster
    url = cluster.node_urls().get(host)
    if not url or not cluster.cluster_token():
        return {"ok": False, "count": 0, "error": "no node agent URL/token for this host"}
    try:
        import base64
        import httpx
        r = httpx.post(f"{url}/workers/files/put", headers=cluster.auth_headers(), timeout=60.0,
                       json={"rel": rel_path, "mode": "secrets", "tar_b64": base64.b64encode(blob).decode()})
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        return {"ok": False, "count": 0, "error": f"{type(e).__name__}: {e}"[:200]}
    if not data.get("ok"):
        return {"ok": False, "count": 0, "error": str(data.get("error"))[:200]}
    return {"ok": True, "count": count, "via": "node_agent"}


def sync_secrets_to_ssh_host(host: str, rel_path: str, repo: Path, files: list[Path]) -> dict:
    """Send .env / secret files to `host`: over SSH stdin tar (never git or CLI args), and when SSH fails through the
    node agent's HTTPS API, as sync_env_files does. A failure of both is logged and returned."""
    if not files:
        return {"ok": True, "count": 0}
    blob = pack_secrets_tar(repo, files)
    quoted_rel = "'" + rel_path.replace("'", "'\\''") + "'"
    remote_cmd = f'target="$HOME/dev/"{quoted_rel} && mkdir -p "$target" && tar -xzf - -C "$target"'
    try:
        r = _ssh_run(host, remote_cmd, input_bytes=blob, timeout=90)
        ssh_err = "" if r.returncode == 0 else r.stderr.decode(errors="replace").strip()[:200] or f"ssh exit {r.returncode}"
    except Exception as e:
        ssh_err = f"{type(e).__name__}: {e}"[:200]
    if not ssh_err:
        return {"ok": True, "count": len(files)}
    res = sync_secrets_to_node_agent(host, rel_path, blob, len(files))
    if res["ok"]:
        log.info("gitsync: secrets for %s reached %s through its node agent (SSH failed: %s)", rel_path, host, ssh_err)
        return res
    log.warning("gitsync: couldn't copy secret files of %s to %s: SSH: %s; node agent: %s",
                rel_path, host, ssh_err, res.get("error"))
    return {"ok": False, "count": 0, "error": f"ssh: {ssh_err}; node agent: {res.get('error')}"[:300]}


def _rel_under_dev(repo: Path) -> str | None:
    try:
        return repo.resolve().relative_to(DEV.resolve()).as_posix()
    except ValueError:
        return None


def sync_folder(
    folder: Path,
    project: str = "",
    hosts: tuple[str, ...] | None = None,
    dry_run: bool = False,
    secrets_only: bool = False,
    projects: dict | None = None,
) -> dict:
    """Ensure GitHub repo (if local-only), sync `dev` locally, and sync `dev` + secrets to `hosts`."""
    hosts = target_nodes() if hosts is None else hosts
    if not folder.exists():
        return {"ok": False, "action": "missing_folder", "folder": str(folder)}

    if secrets_only:
        root = git_root(folder) or folder.resolve()
        res = {"ok": True, "action": "secrets_only", "repo": root, "remote": github_remote_url(root)}
    else:
        try:
            res = ensure_private_github_repo(folder, project=project, push=True, projects=projects, dry_run=dry_run)
        except Exception as e:
            return {"ok": False, "action": "error", "repo": str(folder), "error": str(e)[:250]}
        root = Path(res["repo"])
        if not res["ok"] or dry_run:
            return res
        if res["action"] == "existing":
            res["local_dev"] = sync_dev_local(root)

    rel_path = _rel_under_dev(root)
    remote_url = res.get("remote") or github_remote_url(root)
    secret_files = discover_secret_files(root)
    res["secret_files"] = [f.as_posix() for f in secret_files]
    res["hosts"] = {}

    if not rel_path or not hosts:
        return res

    for host in hosts:
        host_info: dict = {}
        if not secrets_only and remote_url:
            git_res = sync_repo_on_ssh_host(host, rel_path, remote_url, branch="dev")
            if not git_res.get("ok"):
                if agent_res := follow_dev_on_node_agent(host, rel_path):
                    git_res = agent_res
            host_info["git"] = git_res
        if secret_files:
            host_info["secrets"] = sync_secrets_to_ssh_host(host, rel_path, root, secret_files)
        res["hosts"][host] = host_info
    return res


def sync_project(
    project: str,
    hosts: tuple[str, ...] | None = None,
    dry_run: bool = False,
    secrets_only: bool = False,
    projects: dict | None = None,
) -> list[dict]:
    """Sync every unique folder/repo belonging to `project`."""
    if projects is None:
        reload_projects()
        projects = PROJECTS
    cfg = projects.get(project, {})
    seen_roots: set[Path] = set()
    results: list[dict] = []
    for rel in cfg.get("folders", []):
        folder = (DEV / rel).resolve()
        if not folder.exists():
            continue
        root = git_root(folder) or folder
        if root in seen_roots:
            continue
        seen_roots.add(root)
        results.append(
            sync_folder(folder, project=project, hosts=hosts, dry_run=dry_run, secrets_only=secrets_only, projects=projects)
        )
    return results


def sync_all_projects(
    hosts: tuple[str, ...] | None = None,
    dry_run: bool = False,
    local_only: bool = False,
    secrets_only: bool = False,
) -> list[dict]:
    """Sync all configured projects (or only local-only ones without a GitHub remote)."""
    reload_projects()
    seen_roots: set[Path] = set()
    results: list[dict] = []
    for project, cfg in PROJECTS.items():
        for rel in cfg.get("folders", []):
            folder = (DEV / rel).resolve()
            if not folder.exists():
                continue
            root = git_root(folder) or folder
            if root in seen_roots:
                continue
            seen_roots.add(root)
            if local_only and github_remote_url(root):
                continue
            r = sync_folder(folder, project=project, hosts=hosts, dry_run=dry_run, secrets_only=secrets_only)
            r["project"] = project
            results.append(r)
    return results


async def auto_ensure_project(project: str) -> list[dict]:
    """Non-fatal hook called before a worker starts: auto-create private GitHub repo if local-only."""
    if not auto_enabled():
        return []
    try:
        reload_projects()
        results: list[dict] = []
        for rel in PROJECTS.get(project, {}).get("folders", []):
            folder = (DEV / rel).resolve()
            if not folder.exists():
                continue
            root = git_root(folder)
            host = str(PROJECTS.get(project, {}).get("host") or "").strip().lower()
            if root is None and host and host != NODE_NAME:
                # a plain (non-git) copy of a project hosted on another node: git-init-ing it here makes an
                # origin-less stub that diverges from the real checkout (satira effortless_english, ticket 6536eac9)
                continue
            root = root or folder
            if github_remote_url(root):
                continue
            r = await asyncio.to_thread(ensure_private_github_repo, folder, project, "", "", True)
            results.append(r)
            if r.get("action") in ("created", "linked"):
                log.info("gitsync: %s private repo %s for %s", r["action"], r.get("slug"), project)
            elif r.get("action") == "blocked_secrets":
                log.warning("gitsync: blocked auto-push for %s (%s): tracked secrets found", project, root)
        return results
    except Exception as e:
        log.warning("gitsync: auto_ensure_project(%s) failed: %s", project, e)
        return []


# The project whose repo is this assistant itself: its web/ and core/ are served live from the checkouts that
# sync_project("Jarvis") updates. Any ticket (e.g. a "Jarvis App" one) can change that repo through its extra
# worktrees, so every finished ticket syncs it too (ticket cd2704df).
SELF_PROJECT = "Jarvis"


def projects_to_sync(project: str) -> list[str]:
    return [project] if project == SELF_PROJECT else [project, SELF_PROJECT]


async def auto_sync_project(project: str) -> list[dict]:
    """Non-fatal hook called after a ticket finishes: push dev & sync dev + secrets to remote nodes, and on a server
    have the linked Mac follow dev too. Also does so for the Jarvis repo itself, whichever project the ticket was
    in, because tickets of other projects can merge changes to the live website into it."""
    if not auto_enabled():
        return []
    all_results: list[dict] = []
    for proj in projects_to_sync(project):
        try:
            results = await asyncio.wait_for(asyncio.to_thread(sync_project, proj), timeout=240)
            for r in results:
                if r.get("action") in ("created", "linked"):
                    log.info("gitsync: %s private repo %s for %s", r["action"], r.get("slug"), proj)
            # the Mac isn't one of the SSH target nodes, so a server tells it over the Mac link (ticket 3e3f28dd)
            if any(r.get("ok") for r in results):
                await tell_mac_to_follow(proj)
            for r in results:
                for h, info in (r.get("hosts") or {}).items():
                    sec = info.get("secrets")
                    if sec and not sec.get("ok"):
                        log.warning("gitsync: secrets of %s not synced to %s: %s", proj, h, sec.get("error"))
            all_results += results
        except Exception as e:
            log.warning("gitsync: auto_sync_project(%s) failed: %s", proj, e)
    return all_results


async def sync_all_local_async() -> list[dict]:
    """Background sync for newly added local-only projects when projects.json changes."""
    if not auto_enabled():
        return []
    try:
        return await asyncio.wait_for(asyncio.to_thread(sync_all_projects, None, False, True, False), timeout=600)
    except Exception as e:
        log.warning("gitsync: sync_all_local_async failed: %s", e)
        return []
