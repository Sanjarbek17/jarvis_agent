"""Project folders that live outside this node's ~/dev (ticket cefc5569).

Every project folder in config/projects.json is relative to ~/dev. On Satira Jarvis runs as `agents`
(home /home/agents) but the Unity project of "Echoes of the Valley" stays under the `satira` desktop user,
so ~/dev/game/Echoes of the Valley did not exist. config/folder_links.json maps node -> {relative folder:
real absolute folder}; ensure() makes ~/dev/<folder> a symlink to it, so every DEV-relative lookup finds the
real project (and the failover code never clones a second copy over it).
"""
import json
import logging
from pathlib import Path

from core.config import DEV, HERE, NODE_NAME

log = logging.getLogger("jarvis.folderlinks")
LINKS_FILE = HERE / "config" / "folder_links.json"


def ensure(dev: Path | None = None, node: str | None = None, links_file: Path | None = None) -> dict[str, str]:
    """Create the missing symlinks for this node. Returns {folder: "ok"|"exists"|reason}. Never replaces a real folder."""
    dev = dev or DEV
    try:
        data = json.loads((links_file or LINKS_FILE).read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, str] = {}
    for rel, target in (data.get(node or NODE_NAME) or {}).items():
        link, target_p = dev / rel, Path(target)
        if link.is_symlink() and link.resolve() == target_p.resolve():
            out[rel] = "exists"
        elif link.exists() or link.is_symlink():
            out[rel] = "skipped: something else is already at the link path"
        elif not target_p.is_dir():
            out[rel] = f"skipped: {target} is not reachable from this user"
        else:
            try:
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(target_p, target_is_directory=True)
                out[rel] = "ok"
            except OSError as e:
                out[rel] = f"failed: {e}"
        if out[rel] not in ("ok", "exists"):
            log.warning("folder link %s: %s", rel, out[rel])
    return out
