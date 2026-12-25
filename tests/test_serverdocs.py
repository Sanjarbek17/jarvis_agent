"""Server docs: the Mac syncs Drive's Servers folder with ~/dev/servers-docs on each server (ticket 691e63e1).

The "server" here is a local fake home; its side runs the same `python3 -c <treesync source>` the Mac sends over SSH."""
import os
import sys
import time
from pathlib import Path

import pytest

from core import runner, serverdocs, treesync


@pytest.fixture
def env(tmp_path, monkeypatch):
    drive = tmp_path / "drive" / "Servers"
    drive.mkdir(parents=True)
    home = tmp_path / "home"            # the server's (and the Mac's) home: ~/dev/servers-docs, ~/.claude/skills
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SERVERS_DOCS_DRIVE", str(drive))
    monkeypatch.setattr(serverdocs, "SAVED", tmp_path / "saved.json")
    remote = lambda host: serverdocs.Remote(host, argv_prefix=[sys.executable, "-c"])
    sync = lambda: serverdocs.sync_once(hosts=("namangan",), make_remote=remote)["namangan"]
    return drive, home / "dev" / "servers-docs", sync


def write(path: Path, text: str, age: float = 0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if age:
        t = time.time() - age
        os.utime(path, (t, t))


def files(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_text() for p in root.rglob("*") if p.is_file()}


def test_plan_three_way():
    base = {"same": "1", "drive_edit": "1", "server_edit": "1", "both": "1", "drive_del": "1", "server_del": "1"}
    mine = {"same": "1", "drive_edit": "2", "server_edit": "1", "both": "2", "server_del": "1", "new": "x"}
    theirs = {"same": "1", "drive_edit": "1", "server_edit": "3", "both": "3", "drive_del": "1"}
    p = serverdocs.plan(base, mine, theirs)
    assert p["push"] == ["drive_edit", "new"]
    assert p["pull"] == ["server_edit"]
    assert p["delete_theirs"] == ["drive_del"]
    assert p["delete_mine"] == ["server_del"]
    assert p["conflicts"] == ["both"]
    p = serverdocs.plan({"f": "1"}, {}, {"f": "2"})      # deleted in Drive, edited on the server: the edit wins
    assert p["pull"] == ["f"] and not p["delete_mine"]


def test_first_sync_copies_drive_to_the_server(env):
    drive, mirror, sync = env
    write(drive / "Samarkand Server" / "storage" / "sftpgo.md", "# sftpgo\n")
    write(drive / "README.md", "index\n")
    write(drive / ".DS_Store", "junk")
    write(drive / "Plan.gdoc", '{"url": "..."}')
    r = sync()
    assert r["push"] == ["README.md", "Samarkand Server/storage/sftpgo.md"]
    assert files(mirror) == {"README.md": "index\n", "Samarkand Server/storage/sftpgo.md": "# sftpgo\n"}
    assert sync() == {}                                  # nothing changed: nothing to do


def test_edits_go_both_ways_and_deletes_follow(env):
    drive, mirror, sync = env
    write(drive / "a.md", "a1")
    write(drive / "b.md", "b1")
    write(drive / "c.md", "c1")
    sync()
    write(mirror / "a.md", "a2 from a worker on Namangan")      # the Mac was offline meanwhile
    write(mirror / "infra" / "wireguard-relay.md", "new doc")
    write(drive / "b.md", "b2 from Drive")
    (drive / "c.md").unlink()
    r = sync()
    assert r["pull"] == ["a.md", "infra/wireguard-relay.md"] and r["push"] == ["b.md"]
    assert r["delete_theirs"] == ["c.md"]
    assert files(drive) == files(mirror) == {"a.md": "a2 from a worker on Namangan", "b.md": "b2 from Drive",
                                             "infra/wireguard-relay.md": "new doc"}
    (mirror / "infra" / "wireguard-relay.md").unlink()
    assert sync()["delete_mine"] == ["infra/wireguard-relay.md"]
    assert not (drive / "infra").exists()                 # the folder the delete left empty goes too
    assert sync() == {}


def test_conflict_keeps_both_versions(env):
    drive, mirror, sync = env
    write(drive / "x.md", "base")
    sync()
    write(drive / "x.md", "drive edit", age=600)
    write(mirror / "x.md", "server edit")                 # newer
    r = sync()
    [(rel, kept)] = r["conflicts"]
    assert rel == "x.md" and kept.startswith("x.conflict-drive-") and kept.endswith(".md")
    assert files(drive) == files(mirror) == {"x.md": "server edit", kept: "drive edit"}
    write(drive / "x.md", "drive again")                  # newer this time
    write(mirror / "x.md", "server again", age=600)
    [(_, kept2)] = sync()["conflicts"]
    assert kept2.startswith("x.conflict-namangan-")
    assert (mirror / "x.md").read_text() == "drive again" and (drive / kept2).read_text() == "server again"


def test_empty_drive_or_mass_delete_is_not_mirrored(env):
    drive, mirror, sync = env
    for i in range(20):
        write(drive / f"d{i}.md", str(i))
    sync()
    for i in range(20):
        (drive / f"d{i}.md").unlink()
    assert "looks empty" in sync()["skipped"]                     # Drive not mounted / not synced yet
    assert len(files(mirror)) == 20
    write(drive / "d0.md", "0")
    r = sync()
    assert "would delete" in r["skipped"] and len(files(mirror)) == 20
    for i in range(1, 20):                                       # back to normal: the sync carries on
        write(drive / f"d{i}.md", str(i))
    assert sync() == {}


def test_wiped_server_gets_everything_again(env):
    drive, mirror, sync = env
    write(drive / "a.md", "a")
    sync()
    (mirror / "a.md").unlink()
    mirror.rmdir()
    assert sync()["push"] == ["a.md"]                            # not taken as "deleted on the server"
    assert (drive / "a.md").exists() and (mirror / "a.md").read_text() == "a"


def test_skills_go_to_the_server_with_the_mirror_path(env, tmp_path):
    drive, mirror, sync = env
    home = Path(os.environ["HOME"])
    skill = home / ".claude" / "skills" / "servers-docs" / "SKILL.md"
    write(skill, f"Docs: `{drive}/Samarkand Server`\nAlso "
                 "~/Library/CloudStorage/GoogleDrive-x@gmail.com/.shortcut-targets-by-id/1YF/BH Group/Servers/README.md\n")
    serverdocs.sync_skills(serverdocs.Remote("namangan", argv_prefix=[sys.executable, "-c"]), skill.parents[1])
    # the fake server shares the Mac's home here, so the rewritten copy replaced the original: what a server gets
    assert skill.read_text() == "Docs: `~/dev/servers-docs/Samarkand Server`\nAlso ~/dev/servers-docs/README.md\n"
    assert serverdocs.sync_skills(serverdocs.Remote("namangan", argv_prefix=[sys.executable, "-c"]),
                                  skill.parents[1]) == 0


def test_offline_server_is_reported_not_raised(env, monkeypatch):
    drive, mirror, sync = env
    write(drive / "a.md", "a")
    r = serverdocs.sync_once(hosts=("andijon",), make_remote=lambda h: serverdocs.Remote(h, argv_prefix=["false"]))
    assert "error" in r["andijon"]


def test_treesync_rejects_paths_outside_the_root(tmp_path):
    blob = treesync.pack(str(tmp_path), [], {"../evil.md": (b"x", 0), "ok/fine.md": (b"y", 0)})
    assert treesync.apply(str(tmp_path / "root"), blob) == {"written": 1, "deleted": 0}
    assert not (tmp_path / "evil.md").exists()


def test_unreadable_drive_files_do_not_trigger_false_deletions(env, monkeypatch):
    drive, mirror, sync = env
    for i in range(20):
        write(drive / f"d{i}.md", f"v1-{i}")
    sync()
    saved = serverdocs._load()
    saved["cache"].clear()                                       # simulate cache miss so Drive must be read again
    serverdocs._save(saved)

    real_hash = treesync.file_hash
    blocked = {str(drive / f"d{i}.md") for i in range(1, 20)}    # 19 of 20 files unreadable (cloud-only / timeout)

    def flaky_hash(path):
        if path in blocked:
            raise TimeoutError("Drive file hydration timed out")
        return real_hash(path)

    monkeypatch.setattr(treesync, "file_hash", flaky_hash)
    write(drive / "d0.md", "v2-0")                               # the 1 readable file still syncs normally
    r = sync()
    assert "skipped" not in r and "delete_theirs" not in r
    assert r["push"] == ["d0.md"] and r["unreadable"] == 19
    assert len(files(mirror)) == 20
    assert (mirror / "d0.md").read_text() == "v2-0"

    # even when ALL 20 files are unreadable (e.g. cache evicted/mtime changed), base is preserved and nothing is warned
    blocked.add(str(drive / "d0.md"))
    saved = serverdocs._load()
    saved["cache"].clear()
    serverdocs._save(saved)
    r2 = sync()
    assert "skipped" not in r2 and r2["unreadable"] == 20
    assert len(files(mirror)) == 20

    # once Drive recovers, a server-side edit on a previously unreadable file still pulls cleanly
    blocked.clear()
    write(mirror / "d5.md", "server-edit-5")
    r3 = sync()
    assert r3 == {"pull": ["d5.md"]}
    assert (drive / "d5.md").read_text() == "server-edit-5"
    assert sync() == {}


def test_unreadable_dir_and_lstat_error_preserve_cache_and_mirror(env, monkeypatch):
    drive, mirror, sync = env
    for i in range(15):
        write(drive / "sub" / f"f{i}.md", f"s{i}")
    write(drive / "root.md", "r1")
    sync()

    # 1) lstat EIO on one file keeps both its cache entry and mirror file
    real_lstat = os.lstat
    fail_path = str(drive / "root.md")

    def flaky_lstat(path, *args, **kwargs):
        if str(path) == fail_path:
            raise OSError(5, "Input/output error")
        return real_lstat(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "lstat", flaky_lstat)
        r = sync()
    assert "skipped" not in r and r["unreadable"] == 1
    assert "root.md" in serverdocs._load()["cache"]
    assert (mirror / "root.md").read_text() == "r1"

    # 2) unreadable subdirectory (scandir PermissionError) does not delete its 15 files
    subdir = drive / "sub"
    subdir.chmod(0o000)
    try:
        r2 = sync()
    finally:
        subdir.chmod(0o755)
    assert "skipped" not in r2 and r2["unreadable"] == 15
    assert len(files(mirror)) == 16
    assert len(serverdocs._load()["cache"]) == 16
    assert sync() == {}


def test_process_results_stays_quiet_on_unreadable_and_dedupes_real_pauses():
    sent = []
    errors, told, unreadable = {}, set(), {}
    serverdocs._process_results({"skipped": "no Google Drive Servers folder on this Mac"}, errors, told, unreadable,
                                tell=sent.append)
    serverdocs._process_results({"namangan": {"unreadable": 196}}, errors, told, unreadable, tell=sent.append)
    assert sent == []

    # genuine mass-delete pause warns once per host even if count shifts, and resets after normal sync
    serverdocs._process_results({"namangan": {"skipped": "would delete 0 Drive / 15 namangan files at once",
                                              "plan": {"delete_theirs": ["a"]}}},
                                errors, told, unreadable, tell=sent.append)
    serverdocs._process_results({"namangan": {"skipped": "would delete 0 Drive / 16 namangan files at once",
                                              "plan": {"delete_theirs": ["a", "b"]}}},
                                errors, told, unreadable, tell=sent.append)
    assert len(sent) == 1
    serverdocs._process_results({"namangan": {}}, errors, told, unreadable, tell=sent.append)
    assert "namangan" not in told


def test_worker_prompt_says_where_the_docs_are():
    assert "~/dev/servers-docs" in serverdocs.PROMPT_NOTE
    assert "{serverdocs.PROMPT_NOTE}" in Path(runner.__file__).read_text()
