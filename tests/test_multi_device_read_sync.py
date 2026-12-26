"""Ticket 9a3d81f1: multi-device read state sync to prevent notification spam."""
import asyncio
import json
import pytest
from starlette.testclient import TestClient

from core import appserver

AUTH = {"Authorization": "Bearer test-token"}


@pytest.fixture
def app(tmp_path, monkeypatch, sign_in):
    monkeypatch.setattr(appserver, "CHATS", tmp_path / "chats")
    monkeypatch.setattr(appserver, "REPLIES", tmp_path / "replies.json")
    monkeypatch.setattr(appserver, "READS", tmp_path / "reads.json")
    monkeypatch.setattr(appserver, "SESSIONS", tmp_path / "sessions.json")
    sign_in("test-token")

    class FakeBrain:
        session_id = "test-session"
        lock = asyncio.Lock()

        async def reply(self, text):
            return "Test response"

    monkeypatch.setattr(appserver, "_brain", lambda chat: FakeBrain())
    return TestClient(appserver.app)


def test_save_and_load_reads(tmp_path, monkeypatch):
    monkeypatch.setattr(appserver, "CHATS", tmp_path / "chats")
    monkeypatch.setattr(appserver, "READS", tmp_path / "reads.json")
    chat = appserver.new_chat("General", "Test")

    # Initially empty
    assert appserver.load_reads() == {}

    # Save read state
    appserver.save_read(chat["id"], 100.0)
    assert appserver.load_reads() == {chat["id"]: 100.0}
    reloaded_chat = appserver.load_chat(chat["id"])
    assert reloaded_chat.get("last_read") == 100.0

    # Monotonic: older timestamp does not regress
    appserver.save_read(chat["id"], 50.0)
    assert appserver.load_reads()[chat["id"]] == 100.0

    # Newer advances
    appserver.save_read(chat["id"], 150.0)
    assert appserver.load_reads()[chat["id"]] == 150.0


def test_chat_read_endpoint(app):
    chat = app.post("/api/chats", json={"project": "General", "title": "Chat1"}, headers=AUTH).json()
    res = app.post(f"/api/chats/{chat['id']}/read", json={"ts": 200.5}, headers=AUTH)
    assert res.status_code == 200
    assert res.json() == {"ok": True, "chat": chat["id"], "last_read": 200.5, "reads": {chat["id"]: 200.5}}

    # Summary includes last_read
    summary = app.get("/api/chats?project=General", headers=AUTH).json()
    c = next(x for x in summary if x["id"] == chat["id"])
    assert c["last_read"] == 200.5


def test_reading_messages_auto_marks_read(app):
    chat = app.post("/api/chats", json={"project": "General", "title": "Chat2"}, headers=AUTH).json()
    ans = app.post(f"/api/chats/{chat['id']}/messages", json={"text": "Hello"}, headers=AUTH).json()
    assert ans["ts"] > 0

    # Fetching messages (opening the chat on device 1) marks it read
    msgs = app.get(f"/api/chats/{chat['id']}/messages", headers=AUTH).json()
    assert len(msgs) >= 2
    last_ts = msgs[-1]["ts"]

    reads = appserver.load_reads()
    assert reads[chat["id"]] == last_ts


def test_multi_device_notifications_suppressed_if_already_read(app):
    chat = app.post("/api/chats", json={"project": "General", "title": "Chat3"}, headers=AUTH).json()
    ans = app.post(f"/api/chats/{chat['id']}/messages", json={"text": "Question"}, headers=AUTH).json()
    ans_ts = ans["ts"]

    # Before device 1 reads: device 2 would see the reply in notifications
    feed1 = app.get(f"/api/notifications?after={ans_ts - 10}", headers=AUTH).json()
    assert any(r["chat"] == chat["id"] for r in feed1["replies"])

    # Device 1 reads the chat
    app.post(f"/api/chats/{chat['id']}/read", json={"ts": ans_ts}, headers=AUTH)

    # Device 2 now checks /api/notifications:
    # 1. Replies for chat3 are OMITTED because they are already read!
    # 2. reads dict is returned so device 2 can sync badges and clear local notifications!
    feed2 = app.get(f"/api/notifications?after={ans_ts - 10}", headers=AUTH).json()
    assert not any(r["chat"] == chat["id"] for r in feed2["replies"])
    assert feed2["reads"][chat["id"]] == ans_ts


def test_updates_chat_read_suppresses_pushed_notifications(app):
    first = appserver.push("Update 1")
    second = appserver.push("Update 2")

    feed = app.get("/api/notifications", headers=AUTH).json()
    assert len(feed["items"]) == 2

    # Device 1 reads updates chat up to second["ts"]
    app.post(f"/api/chats/{appserver.UPDATES}/read", json={"ts": second["ts"]}, headers=AUTH)

    # Device 2 polls /api/notifications: already-read items are suppressed!
    feed2 = app.get("/api/notifications", headers=AUTH).json()
    assert feed2["items"] == []
    assert feed2["reads"][appserver.UPDATES] == second["ts"]
    assert feed2["unseen_updates"] == 0


def test_push_shares_ts_and_reading_target_chat_suppresses_updates_feed(app):
    chat = app.post("/api/chats", json={"project": "General", "title": "WorkerChat"}, headers=AUTH).json()
    pushed = appserver.push("Worker finished", chat_id=chat["id"])
    assert pushed is not None

    target_msg = appserver.load_chat(chat["id"])["messages"][-1]
    updates_msg = appserver.load_chat(appserver.UPDATES)["messages"][-1]
    assert target_msg["ts"] == updates_msg["ts"] == pushed["ts"]

    feed_before = app.get("/api/notifications", headers=AUTH).json()
    assert len(feed_before["items"]) == 1
    assert feed_before["unseen_updates"] == 1

    # Opening target chat on website marks it read on server
    msgs = app.get(f"/api/chats/{chat['id']}/messages", headers=AUTH).json()
    assert msgs[-1]["ts"] == pushed["ts"]

    # Phone polling /api/notifications no longer receives the already-seen push
    feed_after = app.get("/api/notifications", headers=AUTH).json()
    assert feed_after["items"] == []
    assert feed_after["unseen_updates"] == 0
    assert feed_after["reads"][chat["id"]] == pushed["ts"]


def test_reading_updates_cascades_only_when_no_unseen_replies(app):
    c1 = app.post("/api/chats", json={"project": "General", "title": "PushOnly"}, headers=AUTH).json()
    c2 = app.post("/api/chats", json={"project": "General", "title": "HasReply"}, headers=AUTH).json()

    p1 = appserver.push("Ticket 1 done", chat_id=c1["id"])
    # c2 gets a normal Jarvis reply first (unseen), then a pushed update
    ans = app.post(f"/api/chats/{c2['id']}/messages", json={"text": "Hi"}, headers=AUTH).json()
    p2 = appserver.push("Ticket 2 done", chat_id=c2["id"])

    assert ans["ts"] < p2["ts"]

    res = app.post(f"/api/chats/{appserver.UPDATES}/read", json={"ts": p2["ts"]}, headers=AUTH).json()
    assert res["reads"][appserver.UPDATES] == p2["ts"]
    assert res["reads"][c1["id"]] == p1["ts"]
    assert c2["id"] not in res["reads"]

    feed = app.get("/api/notifications", headers=AUTH).json()
    assert feed["items"] == []
    assert feed["unseen_updates"] == 0
    assert any(r["chat"] == c2["id"] for r in feed["replies"])


def test_peek_messages_does_not_mark_chat_read(app):
    chat = app.post("/api/chats", json={"project": "General", "title": "Peek"}, headers=AUTH).json()
    app.post(f"/api/chats/{chat['id']}/messages", json={"text": "Hello"}, headers=AUTH)

    msgs = app.get(f"/api/chats/{chat['id']}/messages?peek=1", headers=AUTH).json()
    assert len(msgs) >= 2
    assert chat["id"] not in appserver.load_reads()


def test_web_app_js_unread_sync_and_syntax():
    import pathlib
    import shutil
    import subprocess

    node = shutil.which("node")
    assert node, "node is needed to test web/app.js"
    app_js = pathlib.Path(appserver.__file__).resolve().parent.parent / "web" / "app.js"
    assert subprocess.run([node, "--check", str(app_js)], capture_output=True, text=True).returncode == 0

    script = f"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

const ls = new Map([['jarvis.session', 'tok'], ['jarvis.after', '100']]);
const classes = () => ({{ add(){{}}, remove(){{}}, toggle(){{}}, contains(){{ return false; }} }});
const elements = new Map();
const makeEl = (tag) => ({{
  tagName: tag, style: {{}}, dataset: {{}}, classList: classes(), children: [], value: '', scrollHeight: 0, scrollTop: 0, clientHeight: 0,
  append(...kids) {{ this.children.push(...kids); }},
  replaceChildren(...kids) {{ this.children = kids; }},
  addEventListener() {{}},
  setAttribute(k, v) {{ if (k === 'id') elements.set(v, this); }},
  removeAttribute() {{}}, remove() {{}},
  querySelector() {{ return null; }}, focus() {{}},
}});
for (const id of ['root', 'side', 'chats', 'main', 'toasts']) elements.set(id, makeEl('div'));
let apiCalls = [];
let mockFeed = {{ items: [], replies: [], reads: {{}}, unseen_updates: 0 }};
let mockMessages = [];

const ctx = {{
  console, Math, Date, Number, String, Array, Set, Map, JSON, RegExp, Object, Error,
  encodeURIComponent, decodeURIComponent,
  setTimeout, clearTimeout, setInterval: () => 1, clearInterval() {{}},
  queueMicrotask,
  localStorage: {{
    getItem: k => ls.has(k) ? ls.get(k) : null,
    setItem: (k, v) => ls.set(k, String(v)),
    removeItem: k => ls.delete(k),
  }},
  navigator: {{ userAgent: 'Chrome on Linux', mediaDevices: null }},
  location: {{ hash: '#/' }},
  window: {{ isSecureContext: true, addEventListener() {{}} }},
  document: {{
    hidden: false, title: 'Jarvis',
    createElement: makeEl,
    createElementNS: (_, tag) => makeEl(tag),
    createDocumentFragment: () => makeEl('frag'),
    getElementById: id => elements.get(id) || null,
    querySelector: () => null,
    addEventListener() {{}},
  }},
  fetch: async (path) => {{
    apiCalls.push(path);
    if (path === '/api/projects') return {{ ok: true, status: 200, headers: {{ get: () => null }}, json: async () => [{{ name: 'General', about: '' }}] }};
    if (path.startsWith('/api/chats?')) return {{ ok: true, status: 200, headers: {{ get: () => null }}, json: async () => [] }};
    if (path === '/api/workers') return {{ ok: true, status: 200, headers: {{ get: () => null }}, json: async () => ({{ count: 0, workers: [] }}) }};
    if (path.startsWith('/api/notifications')) return {{ ok: true, status: 200, headers: {{ get: () => null }}, json: async () => mockFeed }};
    if (path.endsWith('/messages')) return {{ ok: true, status: 200, headers: {{ get: () => null }}, json: async () => mockMessages }};
    return {{ ok: true, status: 200, headers: {{ get: () => null }}, json: async () => ({{}}) }};
  }},
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(app_js))}, 'utf8'), ctx);

(async () => {{
  await new Promise(r => setTimeout(r, 20));
  // 1. Two notifications arrive: one for chat c1, one for updates
  mockFeed = {{
    items: [
      {{ ts: 200, chat: 'c1', chat_project: 'General', chat_title: 'Chat 1', text: 'Done 1' }},
      {{ ts: 210, chat: 'c2', chat_project: 'General', chat_title: 'Chat 2', text: 'Done 2' }},
    ],
    replies: [],
    reads: {{}},
    unseen_updates: 2,
  }};
  await ctx.pollNews();
  assert.strictEqual(ls.get('jarvis.unread'), '2');
  assert.strictEqual(ctx.document.title, '(2) Jarvis');

  // 2. Opening chat c1 on website immediately clears c1 from Updates unread
  mockMessages = [{{ role: 'jarvis', text: 'Done 1', ts: 200 }}];
  ctx.showChat('General', 'c1');
  await new Promise(r => setTimeout(r, 20));
  assert.strictEqual(ls.get('jarvis.unread'), '1');

  // 3. Phone reads c2 on server -> next pollNews sees reads.c2 = 210 even with empty items
  ctx.showNothing();
  mockFeed = {{ items: [], replies: [], reads: {{ c1: 200, c2: 210 }}, unseen_updates: 0 }};
  await ctx.pollNews();
  assert.strictEqual(ls.get('jarvis.unread'), '0');
  assert.strictEqual(ctx.document.title, 'Jarvis');

  // 4. Push read in Updates on another device also clears unread badge on website
  mockFeed = {{
    items: [{{ ts: 220, chat: '', text: 'Daily summary' }}],
    replies: [],
    reads: {{ c1: 200, c2: 210 }},
    unseen_updates: 1,
  }};
  await ctx.pollNews();
  assert.strictEqual(ls.get('jarvis.unread'), '1');
  mockFeed = {{ items: [], replies: [], reads: {{ c1: 200, c2: 210, updates: 220 }}, unseen_updates: 0 }};
  await ctx.pollNews();
  assert.strictEqual(ls.get('jarvis.unread'), '0');

  // 5. An item the page can't tie to a read (no chat/reads match) is dropped once the server says it's seen
  mockFeed = {{
    items: [{{ ts: 230, chat: '', text: 'Odd one' }}],
    replies: [], reads: {{ c1: 200, c2: 210, updates: 220 }}, unseen_updates: 1, unseen_ts: [230],
  }};
  await ctx.pollNews();
  assert.strictEqual(ls.get('jarvis.unread'), '1');
  mockFeed = {{ items: [], replies: [], reads: {{ c1: 200, c2: 210, updates: 220 }}, unseen_updates: 0, unseen_ts: [] }};
  await ctx.pollNews();
  assert.strictEqual(ls.get('jarvis.unread'), '0');
  process.exit(0);
}})().catch(err => {{ console.error(err); process.exit(1); }});
"""
    res = subprocess.run([node, "-e", script], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr + res.stdout


def test_web_chat_view_reports_read_to_server():
    """Ticket 13b96639: opening a chat on the website must POST /read, or the phone and Updates badge never clear."""
    import pathlib
    app_js = pathlib.Path(appserver.__file__).resolve().parent.parent / "web" / "app.js"
    src = app_js.read_text()
    body = src.split("function reportRead(", 1)[1].split("async function loadMessages", 1)[0]
    assert "/read`" in body and 'method: "POST"' in body
    assert "reportRead(chat, msgs);" in src.split("async function loadMessages", 1)[1]


def test_notifications_wait_wakes_on_read_mark(app, monkeypatch):
    """Ticket 6191ed9d: the phone's waiting request returns as soon as any device marks a chat read."""
    import threading
    import time

    monkeypatch.setattr(appserver, "NOTIFY_WAIT", 5.0)
    chat = app.post("/api/chats", json={"project": "General", "title": "W"}, headers=AUTH).json()
    first = app.get("/api/notifications/wait", headers=AUTH).json()
    assert first["changed"] is False and first["rv"]
    # nothing happens: it holds, then says unchanged
    monkeypatch.setattr(appserver, "NOTIFY_WAIT", 0.5)
    quiet = app.get("/api/notifications/wait", params={"rv": first["rv"]}, headers=AUTH).json()
    assert quiet == {"rv": first["rv"], "changed": False}
    # a read mark from the website wakes it well before the hold ends
    monkeypatch.setattr(appserver, "NOTIFY_WAIT", 5.0)
    threading.Timer(0.5, lambda: app.post(f"/api/chats/{chat['id']}/read", json={"ts": 9.0}, headers=AUTH)).start()
    t0 = time.monotonic()
    woke = app.get("/api/notifications/wait", params={"rv": first["rv"]}, headers=AUTH).json()
    assert woke["changed"] is True and woke["rv"] != first["rv"]
    assert time.monotonic() - t0 < 3


def test_notifications_wait_needs_login(app):
    assert app.get("/api/notifications/wait").status_code == 401


def test_seeing_news_in_its_chat_clears_it_from_notifications_and_keeps_the_rest(app, monkeypatch):
    """Ticket c6383d83: reading a pushed message in its project chat clears it from the Notifications badge
    (unseen_updates / unseen_ts) without opening Notifications; news about other things stays unseen."""
    seen_chat = appserver.new_chat("Audiobook", "Make this site better")
    other_chat = appserver.new_chat("Piano", "Lessons")
    appserver.push("Open the audiobook site", chat_id=seen_chat["id"])
    appserver.push("Piano lesson is ready", chat_id=other_chat["id"])
    appserver.push("Video finished")                          # no chat: only Notifications can show it

    before = app.get("/api/notifications", headers=AUTH).json()
    assert before["unseen_updates"] == 3

    app.get(f"/api/chats/{seen_chat['id']}/messages", headers=AUTH)       # he looks at the chat

    after = app.get("/api/notifications", headers=AUTH).json()
    texts = {m["text"] for m in after["items"]}
    assert after["unseen_updates"] == 2
    assert texts == {"Piano lesson is ready", "Video finished"}
    assert len(after["unseen_ts"]) == 2


def test_peeking_at_a_chat_does_not_clear_its_news(app):
    chat = appserver.new_chat("Audiobook", "Chat")
    appserver.push("News", chat_id=chat["id"])
    app.get(f"/api/chats/{chat['id']}/messages?peek=1", headers=AUTH)
    assert app.get("/api/notifications", headers=AUTH).json()["unseen_updates"] == 1
