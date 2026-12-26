"""Workers must not live in jarvis-node.service's cgroup (ticket fe98fc59)."""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core import workerscope


def test_scoped_cmd_wraps_in_scope(monkeypatch):
    monkeypatch.setattr(workerscope.shutil, "which", lambda n: "/usr/bin/systemd-run")
    monkeypatch.setattr(workerscope.Path, "exists", lambda self: True)
    cmd, env = workerscope.scoped_cmd(["claude", "-p", "x"], "ab/c d")
    assert cmd[:4] == ["/usr/bin/systemd-run", "--user", "--scope", "--quiet"]
    assert cmd[-3:] == ["claude", "-p", "x"] and "--unit=jarvis-worker-ab-c-d-" in " ".join(cmd)
    assert "XDG_RUNTIME_DIR" in env


def test_scoped_cmd_plain_without_systemd(monkeypatch):
    monkeypatch.setattr(workerscope.shutil, "which", lambda n: None)
    assert workerscope.scoped_cmd(["a"], "r") == (["a"], {})
