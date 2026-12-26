import subprocess
from core import paths


def test_worktree_uses_main_checkout(tmp_path):
    main = tmp_path / "jarvis"
    main.mkdir()
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(["git", "-C", str(main), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                    "--allow-empty", "-m", "x"], check=True)
    wt = tmp_path / "jarvis-wt-1"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(wt), "-b", "t"], check=True)
    assert paths.main_checkout(wt) == main
    assert paths.main_checkout(main) == main
