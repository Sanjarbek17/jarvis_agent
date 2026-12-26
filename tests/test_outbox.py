import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as NS

from core import outbox


def test_outbox_send_records_to(tmp_path, monkeypatch):
    monkeypatch.setattr(outbox, "OUTBOX", tmp_path / "out")
    # To mock waiting loop without blocking
    monkeypatch.setattr(outbox.time, "sleep", lambda s: None)

    # When send is called, it writes the note with "to" field
    # We test with wait=0.01 so it times out after writing
    outbox.send(text="test message", to=715393503, wait=0.01)
    notes = list((tmp_path / "out").glob("*.json"))
    assert len(notes) == 1
    data = json.loads(notes[0].read_text())
    assert data["text"] == "test message"
    assert data["to"] == 715393503


def test_outbox_run_routes_to_custom_recipient(tmp_path, monkeypatch):
    monkeypatch.setattr(outbox, "OUTBOX", tmp_path / "out")
    outbox.OUTBOX.mkdir(parents=True, exist_ok=True)

    sent_messages = []
    sent_files = []

    class MockTg:
        async def send_message(self, dest, text, link_preview=False):
            sent_messages.append((dest, text))
            return NS(id=101)

        async def send_file(self, dest, file_path, caption="", force_document=False):
            sent_files.append((dest, file_path, caption))
            return NS(id=102)

    # Note 1: default to owner_id
    (outbox.OUTBOX / "1.json").write_text(json.dumps({
        "text": "msg to owner", "to": 0
    }))
    # Note 2: custom int recipient (e.g. Ikrom)
    (outbox.OUTBOX / "2.json").write_text(json.dumps({
        "text": "msg to ikrom", "to": 715393503
    }))
    # Note 3: custom string recipient (e.g. @username)
    (outbox.OUTBOX / "3.json").write_text(json.dumps({
        "text": "msg to username", "to": "@username"
    }))
    # Note 4: file to custom recipient
    (outbox.OUTBOX / "4.json").write_text(json.dumps({
        "file": "/dummy/path.pdf", "caption": "file caption", "to": "715393503"
    }))

    async def run_test():
        tg = MockTg()
        task = asyncio.create_task(outbox.run(tg, owner_id=12345))
        await asyncio.sleep(0.1)
        task.cancel()

    asyncio.run(run_test())

    assert sent_messages == [
        (12345, "msg to owner"),
        (715393503, "msg to ikrom"),
        ("@username", "msg to username"),
    ]
    assert sent_files == [
        (715393503, "/dummy/path.pdf", "file caption"),
    ]


def _write_projects(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data))
    return path


def test_outbox_suppresses_explicit_stopped_project(tmp_path, monkeypatch):
    pf = _write_projects(tmp_path / "projects.json", {
        "Taxi App": {"stopped": "2026-12-05: Stop taxi project", "folders": ["side_project/taxi_app"]},
        "Jarvis": {"folders": ["side_project/projects/jarvis"]},
    })
    monkeypatch.setattr(outbox, "PROJECTS_FILE", pf)
    monkeypatch.setattr(outbox, "OUTBOX", tmp_path / "out")
    monkeypatch.setattr(outbox.time, "sleep", lambda s: None)

    assert outbox.project_stopped("taxi app") == "2026-12-05: Stop taxi project"
    assert outbox.project_stopped("Jarvis") == ""

    res = outbox.send(text="Backup failed", project="Taxi App", kind="backup_alert", wait=0.01)
    assert res["ok"] is True and res["suppressed"] is True and res["project"] == "Taxi App"
    assert list((tmp_path / "out").glob("*.json")) == []

    outbox.send(text="Board backup failed", project="Jarvis", kind="backup_alert", wait=0.01)
    assert len(list((tmp_path / "out").glob("*.json"))) == 1


def test_outbox_suppresses_legacy_backup_alerts_in_send_and_run(tmp_path, monkeypatch):
    pf = _write_projects(tmp_path / "projects.json", {
        "Taxi App": {"stopped": "2026-12-05: Stop taxi project", "folders": ["side_project/taxi_app"]},
        "Jarvis": {"folders": ["side_project/projects/jarvis"]},
    })
    monkeypatch.setattr(outbox, "PROJECTS_FILE", pf)
    monkeypatch.setattr(outbox, "OUTBOX", tmp_path / "out")
    monkeypatch.setattr(outbox.time, "sleep", lambda s: None)
    outbox.OUTBOX.mkdir(parents=True, exist_ok=True)

    # Legacy caller (without project= kwarg) is suppressed right in send()
    res = outbox.send(
        text="⚠️ Taxi App backups: could not copy the backups from Ikrom's PC (ikrom-pc:taxi_app/backups/). Is the PC on and reachable?",
        key="taxi-backup-alert",
        wait=0.01,
    )
    assert res["suppressed"] is True
    assert list(outbox.OUTBOX.glob("*.json")) == []

    # Even if a legacy alert arrived via relay / direct file drop, outbox.run() suppresses it
    (outbox.OUTBOX / "1_taxi_alert.json").write_text(json.dumps({
        "text": "⚠️ Taxi App backups: could not copy the backups from Ikrom's PC (ikrom-pc:taxi_app/backups/).",
        "key": "taxi-backup-alert",
    }))
    (outbox.OUTBOX / "2_jarvis_alert.json").write_text(json.dumps({
        "text": "⚠️ Jarvis backups: failed",
        "key": "jarvis-backup-alert",
    }))
    (outbox.OUTBOX / "3_plain_note.json").write_text(json.dumps({
        "text": "Taxi App was stopped yesterday.",
    }))

    sent = []

    class MockTg:
        async def send_message(self, dest, text, link_preview=False):
            sent.append((dest, text))
            return NS(id=len(sent))

    async def run_test():
        task = asyncio.create_task(outbox.run(MockTg(), owner_id=99))
        await asyncio.sleep(0.1)
        task.cancel()

    asyncio.run(run_test())

    assert sent == [
        (99, "⚠️ Jarvis backups: failed"),
        (99, "Taxi App was stopped yesterday."),
    ]
    done = json.loads((outbox.OUTBOX / "1_taxi_alert.done").read_text())
    assert done["ok"] is True and done["suppressed"] is True
    assert outbox.suppressed_for_stopped_project({"delete_key": "taxi-backup-alert"}) is None


def test_outbox_send_forwards_optional_flat_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr(outbox, "OUTBOX", tmp_path / "out")
    monkeypatch.setattr(outbox.time, "sleep", lambda s: None)

    outbox.send(
        file="/tmp/extra.jpg",
        to=5002225283,
        project="Apartment Search",
        flat={"key": "@daminovyt", "link": "https://t.me/ijara_kvartiraaa/166282", "place": "🏠 3 rooms, Aeroport"},
        wait=0.01,
    )
    notes = list((tmp_path / "out").glob("*.json"))
    assert len(notes) == 1
    data = json.loads(notes[0].read_text())
    assert data["flat"]["key"] == "@daminovyt"
    assert data["flat"]["link"] == "https://t.me/ijara_kvartiraaa/166282"


def test_outbox_send_and_run_album_with_one_caption(tmp_path, monkeypatch):
    monkeypatch.setattr(outbox, "OUTBOX", tmp_path / "out")
    monkeypatch.setattr(outbox.time, "sleep", lambda s: None)
    p1 = tmp_path / "1.jpg"
    p2 = tmp_path / "2.jpg"
    p1.write_bytes(b"img1")
    p2.write_bytes(b"img2")

    outbox.send(files=[p1, p2], caption="🏠 1 room, Gagaren, $200 a month", to=5002225283, wait=0.01)
    notes = list((tmp_path / "out").glob("*.json"))
    assert len(notes) == 1
    data = json.loads(notes[0].read_text())
    assert data["file"] == ""
    assert data["files"] == [str(p1.resolve()), str(p2.resolve())]

    sent_calls = []

    class MockTg:
        async def send_file(self, dest, file_path, caption="", force_document=False):
            sent_calls.append((dest, file_path, caption, force_document))
            return [NS(id=201, grouped_id=777), NS(id=202, grouped_id=777)]

    async def run_test():
        task = asyncio.create_task(outbox.run(MockTg(), owner_id=99))
        await asyncio.sleep(0.1)
        task.cancel()

    asyncio.run(run_test())
    assert sent_calls == [
        (5002225283, [str(p1.resolve()), str(p2.resolve())], "🏠 1 room, Gagaren, $200 a month", False),
    ]
    done = json.loads(notes[0].with_suffix(".done").read_text())
    assert done["ok"] is True and done["message_id"] == 201


def test_outbox_album_fallback_only_captions_first_file(tmp_path, monkeypatch):
    monkeypatch.setattr(outbox, "OUTBOX", tmp_path / "out")
    outbox.OUTBOX.mkdir(parents=True, exist_ok=True)
    (outbox.OUTBOX / "album.json").write_text(json.dumps({
        "files": ["/tmp/a.jpg", "/tmp/b.jpg"],
        "caption": "🏠 2 rooms, Atlas, $250 a month",
        "to": 5002225283,
    }))

    calls = []

    class FallbackTg:
        async def send_file(self, dest, file_path, caption="", force_document=False):
            calls.append((dest, file_path, caption))
            if isinstance(file_path, list):
                raise RuntimeError("album rejected")
            return NS(id=300 + len(calls), grouped_id=None)

    async def run_test():
        task = asyncio.create_task(outbox.run(FallbackTg(), owner_id=99))
        await asyncio.sleep(0.1)
        task.cancel()

    asyncio.run(run_test())
    assert calls == [
        (5002225283, ["/tmp/a.jpg", "/tmp/b.jpg"], "🏠 2 rooms, Atlas, $250 a month"),
        (5002225283, "/tmp/a.jpg", "🏠 2 rooms, Atlas, $250 a month"),
        (5002225283, "/tmp/b.jpg", ""),
    ]


def test_outbox_relay_preserves_multi_file_album_order(tmp_path, monkeypatch):
    from core import relay
    d1, d2 = tmp_path / "a", tmp_path / "b"
    d1.mkdir()
    d2.mkdir()
    p1 = d1 / "same.jpg"
    p2 = d2 / "same.jpg"
    p1.write_bytes(b"first")
    p2.write_bytes(b"second")

    monkeypatch.setattr(outbox, "VAR", tmp_path / "var")
    monkeypatch.setattr(outbox, "OUTBOX", tmp_path / "var" / "outbox")
    monkeypatch.setattr(relay, "target", lambda: "https://node-namangan.example")
    monkeypatch.setattr(outbox.time, "sleep", lambda s: None)

    captured = {}

    def fake_post(url, path, data, timeout=60):
        if path == "/relay/outbox":
            captured["accepted"] = outbox.accept_relayed(data)
            return captured["accepted"]
        return {"done": True, "result": {"ok": True}}

    monkeypatch.setattr(relay, "post", fake_post)
    res = outbox.send(files=[p1, p2], caption="Album", to=5002225283, wait=5)
    assert res == {"ok": True}
    queued = list(outbox.OUTBOX.glob("*.json"))
    assert len(queued) == 1
    relayed_note = json.loads(queued[0].read_text())
    assert len(relayed_note["files"]) == 2
    assert Path(relayed_note["files"][0]).read_bytes() == b"first"
    assert Path(relayed_note["files"][1]).read_bytes() == b"second"


def test_target_retrying_survives_one_failed_lookup(monkeypatch):
    """Ticket 7c8f49c4: one failed lookup of the node running Jarvis must not read as "nobody runs it"."""
    from core import relay
    answers = iter(["", "", "https://node-x"])
    monkeypatch.setattr(relay, "target", lambda: next(answers))
    monkeypatch.setattr(relay, "runs_jarvis_here", lambda: False)
    monkeypatch.setattr(relay, "configured", lambda: True)
    monkeypatch.setattr(relay.time, "sleep", lambda s: None)
    assert relay.target_retrying(tries=4) == "https://node-x"


def test_target_retrying_gives_up_when_not_clustered(monkeypatch):
    from core import relay
    calls = []
    monkeypatch.setattr(relay, "target", lambda: calls.append(1) or "")
    monkeypatch.setattr(relay, "runs_jarvis_here", lambda: False)
    monkeypatch.setattr(relay, "configured", lambda: False)
    assert relay.target_retrying() == "" and len(calls) == 1
