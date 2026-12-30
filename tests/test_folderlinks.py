import pytest


@pytest.fixture(autouse=True)
def _no_git_config(monkeypatch):
    monkeypatch.setattr("core.folderlinks._trust", lambda repo: None)

import json

from core import folderlinks


def _cfg(tmp_path, target):
    f = tmp_path / "links.json"
    f.write_text(json.dumps({"satira": {"game/Echo X": str(target)}}))
    return f


def test_creates_link_once_and_other_nodes_untouched(tmp_path):
    real = tmp_path / "other_home" / "Echo X"
    real.mkdir(parents=True)
    dev = tmp_path / "dev"
    cfg = _cfg(tmp_path, real)
    assert folderlinks.ensure(dev, "mac", cfg) == {}
    assert folderlinks.ensure(dev, "satira", cfg) == {"game/Echo X": "ok"}
    assert (dev / "game/Echo X").resolve() == real.resolve()
    assert folderlinks.ensure(dev, "satira", cfg) == {"game/Echo X": "exists"}


def test_never_replaces_a_real_folder_or_unreachable_target(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    dev = tmp_path / "dev"
    (dev / "game/Echo X").mkdir(parents=True)
    assert "skipped" in folderlinks.ensure(dev, "satira", _cfg(tmp_path, real))["game/Echo X"]
    assert "not reachable" in folderlinks.ensure(tmp_path / "d2", "satira", _cfg(tmp_path, tmp_path / "nope"))["game/Echo X"]
