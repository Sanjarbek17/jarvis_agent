"""Ticket 50b087e6: the Jarvis app updates itself from the newest published APK."""
import hashlib
from pathlib import Path
import json

import pytest
from starlette.testclient import TestClient

from core import appserver

AUTH = {"Authorization": "Bearer home-token"}


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(appserver, "RELEASES", tmp_path / "rel")
    monkeypatch.setattr(appserver, "SESSIONS", tmp_path / "sessions.json")
    monkeypatch.setenv("APP_TOKEN", "home-token")
    (tmp_path / "rel").mkdir()
    return TestClient(appserver.app), tmp_path / "rel"


def publish(rel, data=b"PK-apk-bytes", **over):
    m = {"version_code": 23, "version_name": "0.23", "file": "jarvis-app-0.23+23.apk",
         "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data), "notes": "faster"} | over
    (rel / m["file"]).write_bytes(data)
    (rel / "latest.json").write_text(json.dumps(m))
    return m


def test_nothing_published(app):
    client, _ = app
    assert client.get("/api/app/latest", headers=AUTH).status_code == 204
    assert client.get("/api/app/apk", headers=AUTH).status_code == 404


def test_latest_and_download(app):
    client, rel = app
    m = publish(rel)
    assert client.get("/api/app/latest").status_code == 401                  # the APK has APP_TOKEN inside
    got = client.get("/api/app/latest", headers=AUTH).json()
    assert got == {"version_code": 23, "version_name": "0.23", "sha256": m["sha256"], "size_bytes": 12, "notes": "faster"}
    r = client.get("/api/app/apk", headers=AUTH)
    assert r.content == b"PK-apk-bytes" and r.headers["content-type"] == "application/vnd.android.package-archive"
    assert client.get("/api/app/apk").status_code == 401


@pytest.mark.parametrize("over", [{"file": "../../.env"}, {"file": "evil.apk"}, {"size_bytes": 999}, {"sha256": "x"},
                                  {"version_code": "23"}, {"version_code": 0}])
def test_bad_manifest_offers_nothing(app, over):
    client, rel = app
    publish(rel, **over) if "file" not in over else (rel / "latest.json").write_text(json.dumps(
        {"version_code": 23, "version_name": "0.23", "file": over["file"], "sha256": "0" * 64, "size_bytes": 1}))
    assert client.get("/api/app/latest", headers=AUTH).status_code == 204
    assert client.get("/api/app/apk", headers=AUTH).status_code == 404


def test_broken_json(app):
    client, rel = app
    (rel / "latest.json").write_text("{nope")
    assert client.get("/api/app/latest", headers=AUTH).status_code == 204


def test_publish_script(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, "scripts")
    import publish_app
    monkeypatch.setattr(publish_app, "RELEASES", tmp_path / "rel")
    versions = iter([(5, "0.5", "com.sanjar.jarvis"), (5, "0.5", "com.sanjar.jarvis"), (6, "0.6", "com.sanjar.jarvis"),
                     (7, "0.7", "com.other.app")])
    monkeypatch.setattr(publish_app, "apk_version", lambda apk: next(versions))
    apk = tmp_path / "app-release.apk"
    apk.write_bytes(b"one")
    r = publish_app.publish(apk, "first")
    assert r["file"] == "jarvis-app-0.5+5.apk" and r["sha256"] == hashlib.sha256(b"one").hexdigest()
    with pytest.raises(SystemExit):                                         # not newer: refused
        publish_app.publish(apk)
    apk.write_bytes(b"two!")
    assert publish_app.publish(apk)["size_bytes"] == 4
    assert json.loads((tmp_path / "rel" / "latest.json").read_text())["version_code"] == 6
    with pytest.raises(SystemExit):                                         # another app's APK
        publish_app.publish(apk)
    monkeypatch.setattr(appserver, "RELEASES", tmp_path / "rel")
    assert appserver.latest_release()["version_name"] == "0.6"


def test_publish_on_the_mac_goes_to_the_node_running_jarvis(tmp_path, monkeypatch, capsys):
    """Ticket 14b8850d: published on the standby Mac, the release only reached the Mac's own copy; the phones ask
    the node running Jarvis. Now the APK goes there and is published by that node's publish_app.py."""
    import base64
    import subprocess
    import sys
    sys.path.insert(0, "scripts")
    import node_agent
    import publish_app
    apk = tmp_path / "app-release.apk"
    apk.write_bytes(b"PK-signed-on-the-mac")
    sent = {}

    def post(url, path, data, timeout=60):
        sent.update(url=url, path=path, data=data)
        ran = {}

        def run(argv, **kw):                         # the node agent runs publish_app.py there, never relaying again
            ran.update(argv=argv, env=kw["env"], data=Path(argv[2]).read_bytes())
            return subprocess.CompletedProcess(argv, 0, "Published Jarvis App 0.42 (42)\n", "")
        monkeypatch.setattr(node_agent.subprocess, "run", run)
        res = node_agent.publish_relayed(data)
        sent["ran"] = ran
        return res
    monkeypatch.setattr(publish_app.relay, "post", post)
    monkeypatch.setattr(publish_app, "apk_version", lambda a: (42, "0.42", "com.sanjar.jarvis"))
    assert publish_app.publish_there("https://node-namangan", apk, "window switcher") == 0
    assert sent["path"] == "/relay/app_release" and base64.b64decode(sent["data"]["b64"]) == b"PK-signed-on-the-mac"
    assert sent["ran"]["data"] == b"PK-signed-on-the-mac" and sent["ran"]["argv"][3] == "window switcher"
    assert sent["ran"]["env"]["JARVIS_NO_RELAY"] == "1"
    assert sent["ran"]["env"]["JARVIS_APK_VERSION"] == "42|0.42|com.sanjar.jarvis"      # the server has no aapt
    assert "Published Jarvis App 0.42" in capsys.readouterr().out
    assert not node_agent.publish_relayed({"b64": "!!"})["ok"]


def test_aapt_is_found_on_a_linux_server_too(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, "scripts")
    import publish_app
    tool = tmp_path / "Sdk" / "build-tools" / "35.0.0" / "aapt"
    tool.parent.mkdir(parents=True)
    tool.write_text("#!/bin/sh\necho \"package: name='com.sanjar.jarvis' versionCode='42' versionName='0.42'\"\n")
    tool.chmod(0o755)
    monkeypatch.setattr(publish_app, "SDKS", [tmp_path / "nope", tmp_path / "Sdk"])
    assert publish_app.apk_version(tmp_path / "x.apk") == (42, "0.42", "com.sanjar.jarvis")
