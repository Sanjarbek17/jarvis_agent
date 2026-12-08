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
