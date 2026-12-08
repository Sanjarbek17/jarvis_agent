"""Tests for core/aptclient.py: dedicated @Clay0406 family Apartment Search client (ticket 7b41551a)."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as NS

from core import aptclient, flatmates


class FakeTG:
    def __init__(self, fail_ids=()):
        self.sent = []
        self.files = []
        self.fail_ids = set(fail_ids)

    async def get_me(self):
        return NS(id=1, username="Jarvis_Sanjar")

    async def get_entity(self, target):
        if target in self.fail_ids:
            raise ValueError("not found")
        if target in (5002225283, "Clay0406"):
            return NS(id=5002225283, username="Clay0406", first_name="Abdumannon", last_name="C")
        raise ValueError("unknown entity")

    async def get_participants(self, chat_id):
        return [
            NS(id=1, username="Jarvis_Sanjar", first_name="Jarvis", bot=False, deleted=False),
            NS(id=flatmates.OWNER_ID, username="Sanjar", first_name="Sanjar", bot=False, deleted=False),
            NS(id=5002225283, username="Clay0406", first_name="Abdumannon", bot=False, deleted=False),
            NS(id=1868330241, username="rustam", first_name="Rustam", bot=False, deleted=False),
            NS(id=1046157991, username="javohir", first_name="Javohir", bot=False, deleted=False),
        ]

    async def send_message(self, to, text, **kw):
        dest = getattr(to, "id", to)
        self.sent.append((dest, text, kw))
        return NS(id=100 + len(self.sent))

    async def send_file(self, to, files, caption="", **kw):
        dest = getattr(to, "id", to)
        self.files.append((dest, files, caption))
        self.sent.append((dest, caption, kw))
        return NS(id=200 + len(self.files))


def _priv_event(sender_id, text="", username="Clay0406", client=None, replied=None, voice=False):
    replies = []

    async def get_sender():
        return NS(id=sender_id, username=username, first_name="Abdumannon")

    async def get_reply_message():
        return NS(message=replied, raw_text=replied) if replied else None

    async def reply(msg_text, **kw):
        replies.append(msg_text)
        return NS(id=300 + len(replies))

    async def download_media(file=None):
        return b"ogg-audio"

    msg = NS(
        id=55,
        raw_text=text,
        voice=object() if voice else None,
        video_note=None,
        audio=None,
        download_media=download_media,
    )
    ev = NS(
        sender_id=sender_id,
        raw_text=text,
        message=msg,
        client=client or FakeTG(),
        get_sender=get_sender,
        get_reply_message=get_reply_message,
        reply=reply,
        _replies=replies,
    )
    return ev


def test_ensure_initialized_and_asked_details_once(monkeypatch):
    monkeypatch.setattr(aptclient, "PROJECTS_FILE", aptclient.STATE_FILE.parent / "missing_projects.json")
    tg = FakeTG(fail_ids={5002225283})  # falls back to @Clay0406 username lookup
    assert asyncio.run(aptclient.ensure_asked_details(tg, owner_id=999)) is True
    assert len(tg.sent) == 2
    assert tg.sent[0][0] == 5002225283
    assert "oilangiz" in tg.sent[0][1]
    assert tg.sent[1][0] == 999
    assert "@Clay0406" in tg.sent[1][1]

    # Second run does NOT re-send
    assert asyncio.run(aptclient.ensure_asked_details(tg, owner_id=999)) is False
    assert len(tg.sent) == 2


def test_is_client_event_only_matches_clay0406(monkeypatch):
    aptclient.ensure_initialized()
    assert asyncio.run(aptclient.is_client_event(_priv_event(5002225283, "hi", username=""))) is True
    assert asyncio.run(aptclient.is_client_event(_priv_event(12345, "hi", username="Clay0406"))) is True
    assert asyncio.run(aptclient.is_client_event(_priv_event(77777, "hi", username="other_user"))) is False

    aptclient.set_active(False)
    assert asyncio.run(aptclient.is_client_event(_priv_event(5002225283, "hi"))) is False


def test_handle_private_updates_config_and_syncs_mac(monkeypatch):
    aptclient.APT_CONFIG.write_text(json.dumps({
        "active": False,
        "city": "Samarkand",
        "people": 5,
        "target_usd": 250,
        "min_usd": 100,
        "max_usd": 320,
        "min_rooms": 2,
        "min_area_m2": 40,
        "usd_uzs": 12500,
        "flatmates": True,
    }))
    aptclient.ensure_initialized()

    mac_calls = []

    async def fake_avail():
        return True

    async def fake_call(op, timeout=60, **args):
        mac_calls.append((op, args))
        if "cat " in args.get("script", ""):
            return {"ok": True, "text": "exit 0\n" + aptclient.APT_CONFIG.read_text()}
        return {"ok": True, "text": "exit 0"}

    monkeypatch.setattr(aptclient, "IS_MAC", False)
    monkeypatch.setattr(aptclient.maclink, "available", fake_avail)
    monkeypatch.setattr(aptclient.maclink, "call", fake_call)

    async def fake_claude(prompt, model="", timeout=0):
        assert "Clay0406" in prompt
        return {
            "reply": "Tushunarli! Samarqandda oilangiz (3 kishi) uchun 2-3 xonali, $250-$350 oralig'ida kvartira qidirishni boshladik.",
            "config_updates": {
                "city": "Samarkand",
                "min_usd": 250,
                "max_usd": 350,
                "min_rooms": 2,
                "people": 3,
                "family_info": "er-xotin va 1 ta farzand",
                "districts": ["Sogdiana", "Sartepo"],
                "preferences": "mebelli bo'lsin",
            },
            "flat_action": None,
            "missing_details": [],
            "notify_sanjar": "Clay0406 gave family details: 2+ rooms, $250-$350, 3 people, Sogdiana/Sartepo.",
        }

    monkeypatch.setattr(aptclient.memory, "_ask_claude_json", fake_claude)

    tg = FakeTG()
    ev = _priv_event(5002225283, "Samarqandda Sogdiana yoki Sartepoda 2-3 xona, 250-350$, oilamiz 3 kishi, mebelli bo'lsin", client=tg)
    assert asyncio.run(aptclient.handle_private(ev)) is True
    assert "Tushunarli!" in ev._replies[0]

    cfg = json.loads(aptclient.APT_CONFIG.read_text())
    assert cfg["active"] is True
    assert cfg["client_only"] is True
    assert cfg["client_username"] == "Clay0406"
    assert cfg["client_id"] == 5002225283
    assert cfg["tenant_type"] == "family"
    assert cfg["flatmates"] is False
    assert cfg["min_usd"] == 250 and cfg["max_usd"] == 350 and cfg["target_usd"] == 300
    assert cfg["people"] == 3
    assert cfg["districts"] == ["Sogdiana", "Sartepo"]
    assert any("__APT_CFG_EOF__" in args.get("script", "") for _, args in mac_calls)
    assert any("Clay0406 gave family details" in text for dest, text, _ in tg.sent if dest == flatmates.OWNER_ID)


def test_handle_private_takes_owner_and_flat_orders(monkeypatch, tmp_path):
    monkeypatch.setattr(flatmates, "FLATMATES_VIEW", aptclient.APT_VIEW)
    monkeypatch.setattr(flatmates, "OWNER_ASKS", tmp_path / "owner_asks")
    monkeypatch.setattr(flatmates, "PROOFS", tmp_path / "proofs")
    monkeypatch.setattr(flatmates, "CHAT", tmp_path / "chat.jsonl")

    aptclient.APT_VIEW.write_text(json.dumps([
        {
            "key": "owner-1",
            "link": "https://t.me/sam_kv/101",
            "place": "🏠 2 rooms, Sogdiana, $300 a month",
            "owner_said": "Available",
            "chat": True,
        }
    ]))
    aptclient.ensure_initialized()

    async def fake_claude(prompt, model="", timeout=0):
        return {
            "reply": "Xo'p, uy egasiga konditsioner va kommunal to'lovlar haqida yozib qo'ydim.",
            "config_updates": {},
            "flat_action": {
                "action": "ask_owner",
                "flat": "1",
                "message": "Konditsioner bormi va kommunal to'lovlar narx ichidami?",
            },
            "missing_details": [],
            "notify_sanjar": "",
        }

    monkeypatch.setattr(aptclient.memory, "_ask_claude_json", fake_claude)

    ev = _priv_event(5002225283, "Egasidan so'rang konditsioner bormi va kommunalkasi qanaqa", replied="🏠 2 rooms, Sogdiana, $300 a month")
    assert asyncio.run(aptclient.handle_private(ev)) is True
    asks = flatmates.owner_asks()
    assert len(asks) == 1
    assert asks[0][1]["key"] == "owner-1"
    assert "Konditsioner" in asks[0][1]["question"]
    assert len(list(aptclient.ORDERS_DIR.glob("*.json"))) == 1


def test_handle_private_transcribes_voice_and_ignores_stranger(monkeypatch):
    aptclient.ensure_initialized()

    async def fake_transcribe(raw):
        assert raw == b"ogg-audio"
        return "Qidiruvni vaqtincha to'xtatib turing"

    async def fake_claude(prompt, model="", timeout=0):
        return {
            "reply": "Xo'p, qidiruvni vaqtincha to'xtatdim.",
            "config_updates": {"active": False},
            "flat_action": None,
            "missing_details": [],
            "notify_sanjar": "Clay0406 paused the search.",
        }

    monkeypatch.setattr(aptclient.memory, "_ask_claude_json", fake_claude)
    aptclient.APT_CONFIG.write_text(json.dumps({"active": True, "usd_uzs": 12500}))

    stranger_ev = _priv_event(999111, "hello", username="stranger")
    assert asyncio.run(aptclient.handle_private(stranger_ev, transcribe=fake_transcribe)) is False

    clay_voice_ev = _priv_event(5002225283, "", voice=True)
    assert asyncio.run(aptclient.handle_private(clay_voice_ev, transcribe=fake_transcribe)) is True
    assert "to'xtatdim" in clay_voice_ev._replies[0]
    assert json.loads(aptclient.APT_CONFIG.read_text())["active"] is False


def test_flatmates_dm_and_post_only_target_clay_when_active(monkeypatch, tmp_path):
    monkeypatch.setattr(flatmates, "DMS", tmp_path / "dms.json")
    monkeypatch.setattr(flatmates, "QUEUE", tmp_path / "queue")
    aptclient.ensure_initialized()

    tg = FakeTG()
    count = asyncio.run(flatmates.dm_members(tg, ["🏠 2 rooms, Sogdiana, $300 a month"]))
    assert count == 1
    assert [dest for dest, _, _ in tg.sent] == [5002225283]
    assert "Flatmates group" not in tg.sent[0][1]
    assert "found this apartment for your search" in tg.sent[0][1]

    tg2 = FakeTG()
    asyncio.run(flatmates.post(tg2, {"text": "💬 Owner's news: Available tomorrow", "key": "k1"}))
    assert [dest for dest, _, _ in tg2.sent] == [5002225283]

    tg3 = FakeTG()
    asyncio.run(flatmates.post(tg3, {"text": "👋 Guys!", "mention": True}))
    assert tg3.sent == []
