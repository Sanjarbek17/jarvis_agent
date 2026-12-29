"""Tests for looking up, downloading, and re-sending files from Telegram chat history (ticket 6ab19561)."""
import asyncio
import datetime as dt
from types import SimpleNamespace as NS

from telethon.tl import types

from core import chatfiles, origin, tools

OWNER = 111
OTHER_USER = 222


def when(hours_ago: float) -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours_ago)


class FakeMsg:
    def __init__(
        self,
        mid: int,
        text: str = "",
        *,
        kind: str = "document",
        name: str | None = None,
        size: int = 2048,
        ext: str = "",
        mime: str = "",
        out: bool = False,
        hours_ago: float = 1.0,
        chat_id: int = OWNER,
        web_preview: object = None,
    ):
        self.id = mid
        self.raw_text = text
        self.out = out
        self.date = when(hours_ago)
        self.chat_id = chat_id
        self.web_preview = web_preview
        self.sticker = object() if kind == "sticker" else None
        self.voice = object() if kind == "voice" else None
        self.video_note = object() if kind == "video_note" else None
        self.video = object() if kind == "video" else None
        self.audio = object() if kind == "audio" else None
        self.photo = object() if kind == "photo" else None
        self.document = object() if kind in ("document", "sticker", "voice", "video_note", "video", "audio") else None
        if kind in ("none", "text"):
            self.document = None
            self.photo = None
            self.file = None
            self.media = None
        else:
            if not ext and name and "." in name:
                ext = "." + name.rsplit(".", 1)[-1]
            self.file = NS(name=name, size=size, ext=ext, mime_type=mime)
            self.media = NS(kind=kind, id=mid)
        self.downloads = 0


class FakeTG:
    def __init__(self, messages: list[FakeMsg]):
        self.messages = list(messages)
        self.sent: list[dict] = []
        self.filters_seen: list[str] = []

    def _matches_filter(self, m: FakeMsg, flt) -> bool:
        if flt is None:
            return True
        if isinstance(flt, types.InputMessagesFilterDocument):
            return m.document is not None and not (m.video or m.voice or m.video_note or m.audio)
        if isinstance(flt, types.InputMessagesFilterPhotos):
            return m.photo is not None
        if isinstance(flt, types.InputMessagesFilterPhotoVideo):
            return m.photo is not None or m.video is not None
        if isinstance(flt, types.InputMessagesFilterRoundVoice):
            return m.voice is not None or m.video_note is not None
        if isinstance(flt, types.InputMessagesFilterMusic):
            return m.audio is not None
        return True

    async def iter_messages(self, peer, limit: int = 200, filter=None):
        self.filters_seen.append(type(filter).__name__ if filter is not None else "None")
        count = 0
        for m in self.messages:
            if m.chat_id != peer:
                continue
            if not self._matches_filter(m, filter):
                continue
            yield m
            count += 1
            if count >= limit:
                break

    async def get_messages(self, peer, ids: int):
        for m in self.messages:
            if m.id == ids:
                return m
        return None

    async def download_media(self, msg, file: str):
        msg.downloads += 1
        with open(file, "wb") as fh:
            fh.write(f"content-of-{msg.id}".encode())
        return file

    async def send_file(self, entity, file, caption: str = "", force_document: bool = False):
        self.sent.append({
            "entity": entity,
            "file": file,
            "caption": caption,
            "force_document": force_document,
        })
        return NS(id=9999)


def test_listing_searches_filters_and_orders_newest_first():
    tg = FakeTG([
        FakeMsg(10, "Plain chat text", kind="text", hours_ago=0.5),
        FakeMsg(11, "Check this link", kind="photo", ext=".jpg", web_preview=object(), hours_ago=0.6),
        FakeMsg(12, "lol", kind="sticker", ext=".webp", out=True, hours_ago=0.7),
        FakeMsg(13, "New APK build ready", kind="document", name="taxi-driver-v2.apk", size=14_500_000,
                mime="application/vnd.android.package-archive", out=True, hours_ago=1.0),
        FakeMsg(14, "Screenshot of dashboard", kind="photo", ext=".jpg", size=245_000,
                mime="image/jpeg", out=True, hours_ago=2.0),
        FakeMsg(15, "Contract signed", kind="document", name="contract_2026.pdf", size=312_000,
                mime="application/pdf", out=False, hours_ago=24 * 10),
        FakeMsg(16, "Old archive", kind="document", name="old.zip", size=1024, out=False, hours_ago=24 * 60),
    ])

    all_out = asyncio.run(chatfiles.listing(tg, OWNER))
    assert "id=13" in all_out and "taxi-driver-v2.apk" in all_out
    assert "id=14" in all_out and "14.jpg" in all_out
    assert "id=15" in all_out and "contract_2026.pdf" in all_out
    assert "id=16" in all_out
    # Text, link previews, and stickers (when kind="") are excluded
    assert "id=10" not in all_out
    assert "id=11" not in all_out
    assert "id=12" not in all_out
    # Newest first order
    assert all_out.index("id=13") < all_out.index("id=14") < all_out.index("id=15") < all_out.index("id=16")

    # Query with multiple tokens matches across filename + caption
    apk_out = asyncio.run(chatfiles.listing(tg, OWNER, query="taxi apk"))
    assert "id=13" in apk_out and "id=14" not in apk_out

    # Filter by sender and days
    sanjar_recent = asyncio.run(chatfiles.listing(tg, OWNER, days=15, sender="sanjar"))
    assert "id=15" in sanjar_recent and "id=13" not in sanjar_recent and "id=16" not in sanjar_recent

    # Kind filter + alias
    photos = asyncio.run(chatfiles.listing(tg, OWNER, kind="image"))
    assert "id=14" in photos and "id=13" not in photos

    # Explicit sticker lookup still works
    stickers = asyncio.run(chatfiles.listing(tg, OWNER, kind="sticker"))
    assert "id=12" in stickers and "id=13" not in stickers


def test_listing_supports_simple_mock_without_filter_kwarg():
    class SimpleTG:
        async def iter_messages(self, peer, limit=50):
            yield FakeMsg(21, "Report", kind="document", name="report.csv", size=512, out=True)

    out = asyncio.run(chatfiles.listing(SimpleTG(), OWNER, query="report"))
    assert "id=21" in out and "report.csv" in out


def test_resend_to_telegram_uses_existing_media_and_enforces_owner_chat(monkeypatch, tmp_path):
    monkeypatch.setattr(chatfiles, "HISTORY_DIR", tmp_path / "history")
    doc = FakeMsg(40, "Here is the build", kind="document", name="app.apk", size=5_000_000, out=True)
    photo = FakeMsg(41, "Screen", kind="photo", ext=".jpg", size=120_000, out=True)
    other_chat = FakeMsg(42, "Private", kind="document", name="secret.pdf", chat_id=OTHER_USER)
    text_only = FakeMsg(43, "Just words", kind="text")
    tg = FakeTG([doc, photo, other_chat, text_only])

    # Re-sending document directly uses msg.media (no download/re-upload)
    res = asyncio.run(chatfiles.resend(tg, OWNER, message_id=40, caption="Re-sent APK"))
    assert "Re-sent app.apk" in res and "id=40" in res
    assert doc.downloads == 0
    assert len(tg.sent) == 1
    assert tg.sent[0]["entity"] == OWNER
    assert tg.sent[0]["file"] is doc.media
    assert tg.sent[0]["caption"] == "Re-sent APK"

    # Re-sending a photo as_document downloads it so force_document=True actually works
    res2 = asyncio.run(chatfiles.resend(tg, OWNER, message_id=41, as_document=True))
    assert "Re-sent 41.jpg" in res2
    assert photo.downloads == 1
    assert tg.sent[1]["force_document"] is True
    assert str(tmp_path / "history" / "41" / "41.jpg") == tg.sent[1]["file"]

    # Messages from other chats or without attachments or missing are rejected
    assert "not from Sanjar's Telegram chat" in asyncio.run(chatfiles.resend(tg, OWNER, message_id=42))
    assert "no file or attachment" in asyncio.run(chatfiles.resend(tg, OWNER, message_id=43))
    assert "was not found" in asyncio.run(chatfiles.resend(tg, OWNER, message_id=999))
    assert len(tg.sent) == 2


def test_resend_to_app_and_inbox_path_restriction(monkeypatch, tmp_path):
    inbox = tmp_path / "inbox"
    monkeypatch.setattr(chatfiles, "INBOX", inbox)
    monkeypatch.setattr(chatfiles, "HISTORY_DIR", inbox / "history")

    pdf = FakeMsg(50, "Invoice", kind="document", name="invoice.pdf", size=4096, out=False)
    huge = FakeMsg(51, "Big video", kind="video", name="big.mp4", size=chatfiles.APP_FILE_MAX + 1, out=True)
    tg = FakeTG([pdf, huge])
    pushed: list[tuple] = []

    async def fake_push(path, caption="", chat_id=""):
        pushed.append((path, caption, chat_id))
        return {"ok": True}

    # From an app chat -> downloads and pushes to that app chat
    res = asyncio.run(chatfiles.resend(
        tg, OWNER, message_id=50, origin_info={"channel": "app", "chat": "chat-abc"}, push_to_app=fake_push
    ))
    assert "Sent invoice.pdf" in res and "this app chat" in res
    assert len(pushed) == 1 and pushed[0][2] == "chat-abc"
    assert pushed[0][0].name == "invoice.pdf"
    assert pushed[0][0].parent.name == "50"

    # Over APP_FILE_MAX -> falls back to Telegram
    res_big = asyncio.run(chatfiles.resend(
        tg, OWNER, message_id=51, origin_info={"channel": "app", "chat": "chat-abc"}, push_to_app=fake_push
    ))
    assert "too large for the app" in res_big and "Telegram" in res_big
    assert len(tg.sent) == 1 and tg.sent[0]["file"] is huge.media

    # Inbox file_path works only inside INBOX
    people_file = inbox / "people" / "42" / "7_index.html"
    people_file.parent.mkdir(parents=True, exist_ok=True)
    people_file.write_text("<html>hi</html>")
    res_inbox = asyncio.run(chatfiles.resend(tg, OWNER, file_path=str(people_file), caption="From Zilola"))
    assert "Re-sent 7_index.html" in res_inbox
    assert tg.sent[1]["file"] == str(people_file.resolve())

    outside = tmp_path / ".env"
    outside.write_text("SECRET=123")
    res_outside = asyncio.run(chatfiles.resend(tg, OWNER, file_path=str(outside)))
    assert "Only files saved under var/state/inbox" in res_outside
    assert len(tg.sent) == 2


def test_download_saves_once_and_respects_limit(monkeypatch, tmp_path):
    monkeypatch.setattr(chatfiles, "HISTORY_DIR", tmp_path / "history")
    doc = FakeMsg(60, "Notes", kind="document", name="notes.txt", size=128)
    big = FakeMsg(61, "Too big", kind="document", name="huge.iso", size=chatfiles.MAX_DOWNLOAD + 1)
    tg = FakeTG([doc, big])

    out1 = asyncio.run(chatfiles.download(tg, OWNER, 60))
    expected = tmp_path / "history" / "60" / "notes.txt"
    assert f"to {expected}" in out1
    assert expected.read_bytes() == b"content-of-60"

    # Calling again reuses the existing file without re-downloading
    asyncio.run(chatfiles.download(tg, OWNER, 60))
    assert doc.downloads == 1

    out_big = asyncio.run(chatfiles.download(tg, OWNER, 61))
    assert "download limit" in out_big and big.downloads == 0


def test_mcp_tools_exposed_and_wired_with_origin(monkeypatch):
    seen: list[tuple] = []

    async def fake_listing(query, days, sender, kind, limit):
        seen.append(("list", query, days, sender, kind, limit))
        return "Telegram chat files/attachments: ..."

    async def fake_resend(**kw):
        seen.append(("resend", kw))
        return "Re-sent ok"

    async def fake_download(mid):
        seen.append(("download", mid))
        return "Downloaded ok"

    monkeypatch.setattr(tools.hooks, "chat_files", fake_listing, raising=False)
    monkeypatch.setattr(tools.hooks, "resend_file", fake_resend, raising=False)
    monkeypatch.setattr(tools.hooks, "download_chat_file", fake_download, raising=False)

    tg_srv = tools.make_server("Telegram")
    call_srv = tools.make_server("Call")
    guest_srv = tools.make_server("Guest")
    group_srv = tools.make_server("Group")

    tg_names = {t.name for t in asyncio.run(tg_srv.list_tools())}
    call_names = {t.name for t in asyncio.run(call_srv.list_tools())}
    guest_names = {t.name for t in asyncio.run(guest_srv.list_tools())}
    group_names = {t.name for t in asyncio.run(group_srv.list_tools())}

    for name in ("telegram_chat_files", "telegram_resend_file", "telegram_download_file"):
        assert name in tg_names
        assert name in call_names
        assert name not in guest_names
        assert name not in group_names

    out1 = str(asyncio.run(tg_srv.call_tool("telegram_chat_files", {"query": "apk", "days": 7, "sender": "jarvis"})))
    assert "Telegram chat files" in out1

    with origin.active("app:chat-xyz"):
        out2 = str(asyncio.run(tg_srv.call_tool("telegram_resend_file", {"message_id": 13, "caption": "hi"})))
    assert "Re-sent ok" in out2

    out3 = str(asyncio.run(tg_srv.call_tool("telegram_download_file", {"message_id": 13})))
    assert "Downloaded ok" in out3

    assert seen[0] == ("list", "apk", 7, "jarvis", "", 20)
    assert seen[1][0] == "resend"
    assert seen[1][1]["message_id"] == 13
    assert seen[1][1]["origin_info"] == {"channel": "app", "chat": "chat-xyz"}
    assert seen[2] == ("download", 13)
