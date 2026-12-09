"""Tests for core/aptclient.py: dedicated @Clay0406 family Apartment Search client (ticket 7b41551a)."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from core import aptclient, config, flatmates, macjobs


@pytest.fixture(autouse=True)
def _no_real_maclink(monkeypatch):
    async def _offline():
        return False

    monkeypatch.setattr(aptclient.maclink, "available", _offline)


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

    from core import board
    monkeypatch.setattr(board, "project_host", lambda p: "mac")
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


def test_mac_group_view_read_cached_and_fallback(monkeypatch, tmp_path):
    from core import board
    monkeypatch.setattr(board, "project_host", lambda p: "mac")
    monkeypatch.setattr(aptclient, "IS_MAC", False)
    monkeypatch.setattr(flatmates, "FLATMATES_VIEW", tmp_path / "missing_local_view.json")
    monkeypatch.setattr(flatmates, "DMS", tmp_path / "dms.json")

    mac_rows = [
        {
            "key": "mac-flat-1",
            "link": "https://t.me/sam_kv/202",
            "place": "🏠 3 rooms, Bogishamol, $350 a month\nNice family flat",
            "owner_said": "Available today",
            "status": "still open",
            "chat": True,
        }
    ]
    calls = []
    online = {"val": True}

    async def fake_avail():
        return online["val"]

    async def fake_call(op, timeout=60, **args):
        calls.append((op, args))
        if op == "apt_view":
            return {"ok": True, "rows": mac_rows}
        return {"ok": False, "error": "unexpected"}

    monkeypatch.setattr(aptclient.maclink, "available", fake_avail)
    monkeypatch.setattr(aptclient.maclink, "call", fake_call)

    # First read fetches from Mac via maclink
    txt1, rows1 = asyncio.run(aptclient._recent_flats_text(5002225283))
    assert "Bogishamol" in txt1
    assert rows1 == mac_rows
    assert len(calls) == 1 and calls[0][0] == "apt_view"

    # Second read within TTL hits in-memory cache without another maclink call
    txt2, rows2 = asyncio.run(aptclient._recent_flats_text(5002225283))
    assert rows2 == mac_rows
    assert len(calls) == 1

    # _match_flat resolves flat from Mac rows even when local APT_VIEW doesn't exist
    row, _ = asyncio.run(aptclient._match_flat("", "Hey Abdumannon,\n\n🏠 3 rooms, Bogishamol, $350 a month", 5002225283))
    assert row["key"] == "mac-flat-1"

    # Expire cache and simulate Mac offline -> falls back to stale cache if local APT_VIEW missing
    aptclient._view_cache["at"] = 0.0
    online["val"] = False
    _, stale_rows = asyncio.run(aptclient._recent_flats_text(5002225283))
    assert stale_rows == mac_rows

    # If local APT_VIEW exists when offline, local APT_VIEW is preferred over stale cache
    aptclient.APT_VIEW.write_text(json.dumps([{"key": "local-1", "place": "Local flat", "status": "still open"}]))
    _, local_rows = asyncio.run(aptclient._recent_flats_text(5002225283))
    assert local_rows[0]["key"] == "local-1"

    # If Mac has older code ("doesn't know the job"), falls back to `run`
    aptclient._view_cache = {"at": 0.0, "rows": None}
    online["val"] = True

    async def fake_call_old_mac(op, timeout=60, **args):
        calls.append((op, args))
        if op == "apt_view":
            return {"ok": False, "error": "The Mac doesn't know the job 'apt_view' (older code there?)."}
        return {"ok": True, "text": "exit 0\n" + json.dumps([{"key": "run-flat-1", "place": "Via run", "status": "still open", "chat": True}])}

    monkeypatch.setattr(aptclient.maclink, "call", fake_call_old_mac)
    txt3, rows3 = asyncio.run(aptclient._recent_flats_text(5002225283))
    assert "Via run" in txt3 and rows3[0]["key"] == "run-flat-1"


def test_apply_flat_action_forwards_to_mac_and_avoids_local_queues(monkeypatch, tmp_path):
    from core import board
    monkeypatch.setattr(board, "project_host", lambda p: "mac")
    monkeypatch.setattr(aptclient, "IS_MAC", False)
    monkeypatch.setattr(flatmates, "FLATMATES_VIEW", tmp_path / "missing_view.json")
    monkeypatch.setattr(flatmates, "OWNER_ASKS", tmp_path / "owner_asks")
    monkeypatch.setattr(flatmates, "PROOFS", tmp_path / "proofs")
    monkeypatch.setattr(flatmates, "CHAT", tmp_path / "chat.jsonl")

    mac_rows = [
        {"key": "owner-mac-1", "link": "https://t.me/sam_kv/303", "place": "🏠 2 rooms, Center, $320", "status": "still open", "chat": True}
    ]
    forwarded = []

    async def fake_avail():
        return True

    async def fake_call(op, timeout=60, **args):
        forwarded.append((op, args))
        if op == "apt_view":
            return {"ok": True, "rows": mac_rows}
        if op == "apt_order":
            return {"ok": True, "written": True}
        return {"ok": False, "error": "unexpected"}

    monkeypatch.setattr(aptclient.maclink, "available", fake_avail)
    monkeypatch.setattr(aptclient.maclink, "call", fake_call)

    st = aptclient.ensure_initialized()

    # 1. ask_owner -> forwarded to Mac, NOT kept in local OWNER_ASKS
    assert asyncio.run(aptclient._apply_flat_action(
        {"action": "ask_owner", "flat": "1", "message": "Is Wi-Fi included?"}, st, "", "", rows=mac_rows
    )) is True
    assert flatmates.owner_asks() == []
    assert forwarded[-1] == ("apt_order", {
        "kind": "ask_owner", "key": "owner-mac-1", "text": "Is Wi-Fi included?",
        "asker": aptclient.CLIENT_NAME, "reply_to": 0, "ts": forwarded[-1][1]["ts"],
    })

    # 2. tell_owner -> forwarded to Mac, NOT kept in local OWNER_ASKS
    assert asyncio.run(aptclient._apply_flat_action(
        {"action": "tell_owner", "flat": "https://t.me/sam_kv/303", "message": "We can view at 18:00"}, st, "", "", rows=mac_rows
    )) is True
    assert flatmates.owner_asks() == []
    assert forwarded[-1][1]["kind"] == "tell_owner"
    assert forwarded[-1][1]["key"] == "owner-mac-1"

    # 3. proof -> forwarded to Mac, NOT kept in local PROOFS
    assert asyncio.run(aptclient._apply_flat_action(
        {"action": "proof", "flat": "Center", "message": ""}, st, "", "Here is the chat", rows=mac_rows
    )) is True
    assert flatmates.proof_requests() == []
    assert forwarded[-1][1]["kind"] == "proof"
    assert forwarded[-1][1]["text"] == "Here is the chat"

    # 4. viewing_time and reject -> written to local CHAT (for cluster sync) AND forwarded to Mac immediately
    assert asyncio.run(aptclient._apply_flat_action(
        {"action": "viewing_time", "flat": "1", "message": "Tomorrow at 17:00"}, st, "", "", rows=mac_rows
    )) is True
    assert asyncio.run(aptclient._apply_flat_action(
        {"action": "reject", "flat": "1", "message": "Too far from center"}, st, "", "", rows=mac_rows
    )) is True
    chat_lines = flatmates._chat()
    assert [c["text"] for c in chat_lines] == ["[viewing_time] Tomorrow at 17:00", "[reject] Too far from center"]
    rem_calls = [args for op, args in forwarded if op == "apt_order" and args["kind"] == "remember"]
    assert [c["text"] for c in rem_calls] == ["[viewing_time] Tomorrow at 17:00", "[reject] Too far from center"]

    # 5. Transition fallback: if Mac returns "doesn't know the job" for apt_order, falls back to `run`
    run_calls = []

    async def fake_call_old(op, timeout=60, **args):
        if op == "apt_order":
            return {"ok": False, "error": "The Mac doesn't know the job 'apt_order' (older code there?)."}
        if op == "run":
            run_calls.append(args.get("script", ""))
            return {"ok": True, "text": "exit 0"}
        return {"ok": False}

    monkeypatch.setattr(aptclient.maclink, "call", fake_call_old)
    assert asyncio.run(aptclient._apply_flat_action(
        {"action": "ask_owner", "flat": "1", "message": "Pets ok?"}, st, "", "", rows=mac_rows
    )) is True
    assert len(run_calls) == 1 and "__APT_ORD_EOF__" in run_calls[0]
    assert flatmates.owner_asks() == []


def test_macjobs_apt_view_and_apt_order_handlers(monkeypatch, tmp_path):
    view_file = tmp_path / "group_view.json"
    view_file.write_text(json.dumps([{"key": "k-mac", "place": "Mac flat", "status": "still open", "chat": True}]))
    monkeypatch.setattr(config, "FLATMATES_VIEW", view_file)
    monkeypatch.setattr(flatmates, "OWNER_ASKS", tmp_path / "owner_asks")
    monkeypatch.setattr(flatmates, "PROOFS", tmp_path / "proofs")
    monkeypatch.setattr(flatmates, "CHAT", tmp_path / "chat.jsonl")

    handlers = macjobs.handlers(None, None)
    v_res = asyncio.run(handlers["apt_view"]({}))
    assert v_res["rows"][0]["key"] == "k-mac"

    assert asyncio.run(handlers["apt_order"]({"kind": "ask_owner", "key": "k-mac", "text": "Gas?", "asker": "Abdumannon", "reply_to": 0})) == {"written": True}
    assert asyncio.run(handlers["apt_order"]({"kind": "tell_owner", "key": "k-mac", "text": "Coming at 5", "asker": "Abdumannon"})) == {"written": True}
    assert asyncio.run(handlers["apt_order"]({"kind": "proof", "key": "k-mac", "text": "Proof caption", "reply_to": 0})) == {"written": True}
    assert asyncio.run(handlers["apt_order"]({"kind": "remember", "text": "[viewing_time] 17:00", "asker": "Abdumannon", "ts": 1234.5})) == {"written": True}

    asks = [a for _, a in flatmates.owner_asks()]
    assert len(asks) == 2
    assert any(a.get("question") == "Gas?" and a.get("asker") == "Abdumannon" for a in asks)
    assert any(a.get("say") == "Coming at 5" and a.get("asker") == "Abdumannon" for a in asks)
    proofs = flatmates.proof_requests()
    assert len(proofs) == 1 and proofs[0][1]["key"] == "k-mac"
    chat = flatmates._chat()
    assert len(chat) == 1 and chat[0]["text"] == "[viewing_time] 17:00" and chat[0]["ts"] == 1234.5


def test_aptclient_uses_local_view_and_orders_when_hosted_on_server(monkeypatch, tmp_path):
    from core import board

    aptclient.APT_CONFIG.write_text(json.dumps({"active": False, "city": "Samarkand", "max_usd": 350}))
    aptclient.APT_VIEW.write_text(json.dumps([
        {"key": "srv-1", "link": "https://t.me/sam_kv/901", "place": "🏠 2 rooms, Center, $320", "status": "still open", "chat": True}
    ]))
    monkeypatch.setattr(flatmates, "OWNER_ASKS", tmp_path / "owner_asks")
    monkeypatch.setattr(flatmates, "PROOFS", tmp_path / "proofs")
    monkeypatch.setattr(flatmates, "CHAT", tmp_path / "chat.jsonl")
    monkeypatch.setattr(board, "project_host", lambda p: "namangan")
    monkeypatch.setattr(aptclient, "IS_MAC", False)

    mac_calls = []

    async def fake_avail():
        return True

    async def fake_call(op, timeout=60, **args):
        mac_calls.append((op, args))
        return {"ok": True}

    monkeypatch.setattr(aptclient.maclink, "available", fake_avail)
    monkeypatch.setattr(aptclient.maclink, "call", fake_call)

    cfg = asyncio.run(aptclient.update_apt_config({"active": True, "min_rooms": 2}))
    assert cfg["city"] == "Samarkand" and cfg["max_usd"] == 350 and cfg["min_rooms"] == 2 and cfg["active"] is True

    txt, rows = asyncio.run(aptclient._recent_flats_text(5002225283))
    assert "Center" in txt and rows[0]["key"] == "srv-1"

    st = aptclient.ensure_initialized()
    assert asyncio.run(aptclient._apply_flat_action(
        {"action": "ask_owner", "flat": "1", "message": "Gas ok?"}, st, "", "", rows=rows
    )) is True
    assert asyncio.run(aptclient._apply_flat_action(
        {"action": "proof", "flat": "1", "message": ""}, st, "", "Proof", rows=rows
    )) is True
    assert asyncio.run(aptclient._apply_flat_action(
        {"action": "approve", "flat": "1", "message": "Looks good"}, st, "", "", rows=rows
    )) is True

    assert len(flatmates.owner_asks()) == 1
    assert len(flatmates.proof_requests()) == 1
    assert len(flatmates._chat()) == 1
    assert mac_calls == []


def test_outbox_media_context_tracks_uncaptioned_photos_and_voices(monkeypatch, tmp_path):
    from core import outbox

    monkeypatch.setattr(outbox, "OUTBOX", tmp_path / "out")
    outbox.OUTBOX.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(flatmates, "FLATMATES_VIEW", aptclient.APT_VIEW)
    monkeypatch.setattr(flatmates, "OWNER_ASKS", tmp_path / "owner_asks")

    aptclient.APT_VIEW.write_text(json.dumps([
        {
            "key": "@usmanovmaga",
            "link": "https://t.me/samkvartira/9376",
            "place": "🏠 2 rooms, Atlas, $250 a month\nhttps://t.me/samkvartira/9376",
            "status": "still open",
            "chat": True,
        }
    ]))
    aptclient.ensure_initialized()

    sent_log = []

    class OutboxTG(FakeTG):
        async def send_message(self, dest, text, link_preview=False):
            mid = 500 + len(sent_log) + 1
            sent_log.append(("msg", mid, dest, text))
            return NS(id=mid, out=True, raw_text=text, message=text, grouped_id=None)

        async def send_file(self, dest, file_path, caption="", force_document=False):
            mid = 500 + len(sent_log) + 1
            sent_log.append(("file", mid, dest, file_path, caption))
            return NS(id=mid, out=True, raw_text=caption, message=caption, grouped_id=None)

    # 1. Main flat photo with caption
    (outbox.OUTBOX / "01.json").write_text(json.dumps({
        "file": "/tmp/p0.jpg",
        "caption": "🏠 2 rooms, Atlas, $250 a month\nhttps://t.me/samkvartira/9376",
        "to": 5002225283,
        "project": "Apartment Search",
    }))
    # 2. Extra uncaptioned photo for the same flat
    (outbox.OUTBOX / "02.json").write_text(json.dumps({
        "file": "/tmp/p1.jpg",
        "caption": "",
        "to": 5002225283,
        "project": "Apartment Search",
    }))
    # 3. Owner's voice message with generic caption
    (outbox.OUTBOX / "03.json").write_text(json.dumps({
        "file": "/tmp/6769.ogg",
        "caption": "The owner's voice message",
        "to": 5002225283,
        "project": "Apartment Search",
    }))
    # 4. Unrelated text status message (must NOT inherit last_flat)
    (outbox.OUTBOX / "04.json").write_text(json.dumps({
        "text": "We aren't talking to that owner right now, so I couldn't ask them.",
        "to": 5002225283,
        "project": "Apartment Search",
    }))

    tg = OutboxTG()

    async def run_outbox():
        task = asyncio.create_task(outbox.run(tg, owner_id=999))
        await asyncio.sleep(0.15)
        task.cancel()

    asyncio.run(run_outbox())
    assert len(sent_log) == 4
    extra_photo_id = sent_log[1][1]
    voice_msg_id = sent_log[2][1]
    status_msg_id = sent_log[3][1]

    assert aptclient._lookup_message_flat(status_msg_id) == {}
    assert aptclient._lookup_message_flat(extra_photo_id)["key"] == "@usmanovmaga"
    assert aptclient._lookup_message_flat(voice_msg_id)["link"] == "https://t.me/samkvartira/9376"

    prompts_seen = []

    async def fake_claude(prompt, model="", timeout=0):
        prompts_seen.append(prompt)
        return {
            "reply": "Bu Atlasdagi 2 xonali kvartira ($250) egasining ovozli xabari.",
            "config_updates": {},
            "flat_action": {"action": "ask_owner", "flat": None, "message": "Agentlik xizmati bormi?"},
            "missing_details": [],
            "notify_sanjar": "",
        }

    monkeypatch.setattr(aptclient.memory, "_ask_claude_json", fake_claude)

    async def fake_reply_voice(raw):
        return "Ertaga soat beshda ko'rsangiz bo'ladi"

    async def dl_voice(file=None):
        return b"voice-bytes"

    replied_voice = NS(
        id=voice_msg_id,
        message="The owner's voice message",
        raw_text="The owner's voice message",
        voice=object(),
        video_note=None,
        audio=None,
        video=None,
        photo=None,
        geo=None,
        document=None,
        grouped_id=None,
        download_media=dl_voice,
    )
    ev = _priv_event(5002225283, "bu qaysi kvartiraniki", client=tg)

    async def get_reply_voice():
        return replied_voice

    ev.get_reply_message = get_reply_voice
    assert asyncio.run(aptclient.handle_private(ev, transcribe=fake_reply_voice)) is True
    assert "Atlas" in prompts_seen[0]
    assert "https://t.me/samkvartira/9376" in prompts_seen[0]
    assert "Ertaga soat beshda" in prompts_seen[0]
    asks = flatmates.owner_asks()
    assert len(asks) == 1 and asks[0][1]["key"] == "@usmanovmaga"


def test_reply_to_untracked_album_or_preceding_flat_resolves_from_chat_and_never_escalates_missing_context(monkeypatch):
    aptclient.ensure_initialized()

    chat_msgs = [
        NS(id=900, out=True, raw_text="🏠 3 rooms, Aeroport, Farovon city, $200 a month\nhttps://t.me/ijara_kvartiraaa/166282", message="🏠 3 rooms, Aeroport, Farovon city, $200 a month\nhttps://t.me/ijara_kvartiraaa/166282", grouped_id=77, date=None),
        NS(id=901, out=True, raw_text="", message="", grouped_id=77, photo=object(), date=None),
        NS(id=902, out=True, raw_text="The owner's voice message", message="The owner's voice message", grouped_id=None, voice=object(), date=None),
    ]

    class ChatTG(FakeTG):
        async def iter_messages(self, peer, limit=25, offset_id=0):
            for m in reversed(chat_msgs):
                yield m

    tg = ChatTG()
    prompts = []

    async def fake_claude(prompt, model="", timeout=0):
        prompts.append(prompt)
        return {
            "reply": "Bu Aeroport, Farovon citydagi 3 xonali kvartira ($200) e'loni.",
            "config_updates": {},
            "flat_action": None,
            "missing_details": [],
            "notify_sanjar": "",
        }

    monkeypatch.setattr(aptclient.memory, "_ask_claude_json", fake_claude)

    # Reply to untracked message 902 (voice message preceded by flat 900)
    ev = _priv_event(5002225283, "bu qaysi kvartiraniki", client=tg)

    async def get_reply_902():
        return chat_msgs[2]

    ev.get_reply_message = get_reply_902
    assert asyncio.run(aptclient.handle_private(ev)) is True
    assert "Aeroport, Farovon city" in prompts[0]
    assert "https://t.me/ijara_kvartiraaa/166282" in prompts[0]

    # Now simulate an unmatchable message where Claude still tries to escalate missing context -> must be suppressed
    class EmptyChatTG(FakeTG):
        async def iter_messages(self, peer, limit=25, offset_id=0):
            if False:
                yield None

    tg2 = EmptyChatTG()

    async def fake_claude_escalates(prompt, model="", timeout=0):
        return {
            "reply": "Iltimos, qaysi e'lon haqida so'rayotganingizni ko'rsatib yuboring.",
            "config_updates": {},
            "flat_action": None,
            "missing_details": [],
            "notify_sanjar": "Client asked which flat the forwarded owner's voice message belongs to, but the flat is not identified in the current context; please check and clarify.",
        }

    monkeypatch.setattr(aptclient.memory, "_ask_claude_json", fake_claude_escalates)
    ev2 = _priv_event(5002225283, "bu qaysi kvartiraniki", client=tg2)

    async def get_reply_unknown():
        return NS(id=9999, message="", raw_text="", voice=object())

    ev2.get_reply_message = get_reply_unknown
    assert asyncio.run(aptclient.handle_private(ev2)) is True
    assert [m for m in tg2.sent if m[0] == flatmates.OWNER_ID] == []
    assert "ko'rsatib yuboring" in ev2._replies[0]


def test_flatmates_dm_album_tracks_media_ids_for_clay(monkeypatch, tmp_path):
    monkeypatch.setattr(flatmates, "DMS", tmp_path / "dms.json")
    aptclient.ensure_initialized()
    p1 = tmp_path / "a.jpg"
    p2 = tmp_path / "b.jpg"
    p1.write_bytes(b"img1")
    p2.write_bytes(b"img2")

    class AlbumTG(FakeTG):
        async def send_file(self, to, files, caption="", **kw):
            dest = getattr(to, "id", to)
            self.files.append((dest, files, caption))
            return [
                NS(id=701, grouped_id=888, raw_text=caption, message=caption),
                NS(id=702, grouped_id=888, raw_text="", message=""),
            ]

    tg = AlbumTG()
    count = asyncio.run(flatmates.dm_members(tg, ["🏠 2 rooms, Sogdiana, $300 a month"], photos=[str(p1), str(p2)]))
    assert count == 1
    assert "Sogdiana" in aptclient._lookup_message_flat(702)["place"]


def test_outbox_album_tracks_media_ids_and_grouped_id(monkeypatch, tmp_path):
    from core import outbox

    monkeypatch.setattr(outbox, "OUTBOX", tmp_path / "out")
    outbox.OUTBOX.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(flatmates, "FLATMATES_VIEW", aptclient.APT_VIEW)
    aptclient.APT_VIEW.write_text(json.dumps([
        {
            "key": "@xolboyev_dilmurod01",
            "link": "https://t.me/ijara_arenda_samarqant/109015",
            "place": "🏠 1 room, Gagaren, Aziz bozor, Festival, $200 a month\nhttps://t.me/ijara_arenda_samarqant/109015",
            "status": "still open",
            "chat": True,
        }
    ]))
    aptclient.ensure_initialized()

    class AlbumOutboxTG(FakeTG):
        async def send_file(self, dest, file_path, caption="", force_document=False):
            return [
                NS(id=801, out=True, raw_text=caption, message=caption, grouped_id=999),
                NS(id=802, out=True, raw_text="", message="", grouped_id=999),
            ]

    (outbox.OUTBOX / "album.json").write_text(json.dumps({
        "files": ["/tmp/1.jpg", "/tmp/2.jpg"],
        "caption": "📷 Photos\n🏠 1 room, Gagaren, Aziz bozor, Festival, $200 a month\nhttps://t.me/ijara_arenda_samarqant/109015",
        "to": 5002225283,
        "project": "Apartment Search",
    }))

    async def run_outbox():
        task = asyncio.create_task(outbox.run(AlbumOutboxTG(), owner_id=999))
        await asyncio.sleep(0.1)
        task.cancel()

    asyncio.run(run_outbox())
    assert aptclient._lookup_message_flat(801)["key"] == "@xolboyev_dilmurod01"
    assert aptclient._lookup_message_flat(802)["key"] == "@xolboyev_dilmurod01"
    assert aptclient._lookup_message_flat(802)["media_kind"] == "photo"
    assert aptclient._lookup_message_flat(grouped_id=999)["link"] == "https://t.me/ijara_arenda_samarqant/109015"
