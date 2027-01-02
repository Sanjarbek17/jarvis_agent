"""The blog: a draft goes to Sanjar only, and only his own OK posts that exact text, once (ticket c558983c).
Telegram is a fake here: nothing can reach the real channel."""
import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from core import blog, localboard, origin, outbox, showfirst, tools

OWNER = 42
TEXT = "Agentlar bilan ishlash **haqida** bir voqea: `kod` o'zini tekshirmadi.\n\n" + "Ikkinchi agent xatoni topdi. " * 10
TEXT = TEXT.strip()
NEW = "Yangi matn. " + TEXT


class FakeTelegram:
    def __init__(self):
        self.sent, self.fail, self.fail_read = [], None, False

    def to(self, who):
        return [m.raw_text for m in self.sent if m.to == who]

    async def send_message(self, to, text, **kw):
        assert kw.get("parse_mode", "default") is None       # markdown parsing would change the text he approved
        if self.fail == "before" and to == blog.CHANNEL:
            raise ConnectionError("refused")
        m = SimpleNamespace(id=len(self.sent) + 1, to=to, raw_text=text)
        self.sent.append(m)
        if self.fail == "after" and to == blog.CHANNEL:
            self.fail_read = self.fail_read_after
            raise ConnectionError("lost the answer")
        return m

    fail_read_after = False

    async def iter_messages(self, channel, limit):
        if self.fail_read:
            raise ConnectionError("no read")
        for m in reversed([m for m in self.sent if m.to == channel][-limit:]):
            yield m


@pytest.fixture
def tg(monkeypatch, tmp_path):
    t = FakeTelegram()
    monkeypatch.setattr(blog, "FILE", tmp_path / "blog.json")
    monkeypatch.setattr(localboard, "DB", tmp_path / "boards.db")
    monkeypatch.setattr(blog, "PROJECTS", {"Blog": {"local": True}})
    monkeypatch.setattr(blog, "reload_projects", lambda: False)
    monkeypatch.setattr(blog, "project_stopped", lambda p: "")
    monkeypatch.setattr(blog.logmask, "table", lambda: [("s3cr3t-value-1", "API_KEY")])
    monkeypatch.setattr(blog, "_lock", asyncio.Lock())
    monkeypatch.setattr(blog, "_told", lambda *a: None)
    blog.setup(t, OWNER)
    return t


def agreed_idea():
    """An idea he agreed to, straight into the state file (no writing ticket on the board)."""
    data = blog.load()
    ref = blog._add_idea(data, title="critic loop", agreed="helps people who trust the first answer", status="agreed")
    blog._save(data)
    return ref


def draft(text=TEXT, **kw):
    if "ref" not in kw and "idea" not in kw:
        kw["idea"] = agreed_idea()
    return asyncio.run(blog.submit({"action": "draft", "title": "critic loop", "text": text, **kw}))


def decide(action, ref="B1", words="ok", his=True, tool="blog_decide", **kw):
    async def go():
        with origin.turn(his):
            return str(await tools.make_server("Telegram").call_tool(
                tool, {"action": action, "ref": ref, "sanjar_words": words, **kw}))
    return asyncio.run(go())


IDEA = {"title": "The agent said done, but it isn't", "who": "people who use agents daily", "why": "they ship broken work",
        "against": "everyone says test your code"}


def idea(**kw):
    return asyncio.run(blog.submit({"action": "idea", **IDEA, **kw}))


def settle(action, ref="", **kw):
    return decide(action, ref, tool="blog_idea", **kw)


def state(ref="B1"):
    return json.loads(blog.FILE.read_text())["drafts"][ref]["status"]


def test_a_draft_reaches_only_sanjar(tg):
    assert draft()["ok"]
    assert len(tg.to(OWNER)) == 1 and tg.to(OWNER)[0].endswith(TEXT) and not tg.to(blog.CHANNEL)


def test_approve_posts_the_exact_text_once(tg):
    draft()
    assert "Posted exactly" in decide("approve", version=1)
    assert "Already posted" in decide("approve", version=1)
    assert tg.to(blog.CHANNEL) == [TEXT]


def test_two_approvals_at_the_same_moment_post_once(tg):
    draft()

    async def both():
        with origin.turn(True):
            await asyncio.gather(blog.approve("B1", 1), blog.approve("b1", 1))
    asyncio.run(both())
    assert tg.to(blog.CHANNEL) == [TEXT]


def test_no_answer_posts_nothing(tg):
    draft()
    for day in range(1, 29):
        asyncio.run(blog.tick(datetime(2027, 1, day, 12, tzinfo=blog.TZ)))
    assert not tg.to(blog.CHANNEL) and state() == "waiting"


def test_skip_posts_nothing_and_ends_it(tg):
    draft()
    assert "Nothing was posted" in decide("skip", words="no")
    assert "NOT POSTED" in decide("approve", version=1)
    assert not tg.to(blog.CHANNEL)


def test_a_change_gets_a_new_version_and_the_old_ok_does_not_count_for_it(tg):
    draft()
    decide("change", words="shorter", changes="make it shorter")
    t, = localboard.tickets("Blog")
    body = localboard.details(t.ref)["text"]
    assert t.jarvis == "Queued" and TEXT in body and "make it shorter" in body and "--ref B1" in body
    assert "already writing" in decide("change", words="and funnier", changes="funnier")
    assert draft(NEW, ref="B1")["ok"]
    assert tg.to(OWNER)[-1].endswith(NEW) and "version 2" in tg.to(OWNER)[-1]
    assert "NOT POSTED" in decide("approve", version=1) and not tg.to(blog.CHANNEL)
    decide("approve", version=2)
    assert tg.to(blog.CHANNEL) == [NEW]


def test_a_failed_change_ticket_can_be_filed_again(tg):
    draft()
    decide("change", changes="shorter")
    localboard.set_fields(localboard.tickets("Blog")[0].ref, jarvis="Failed")
    decide("change", changes="shorter")
    assert len(localboard.tickets("Blog")) == 2


def test_his_own_text_is_shown_first_not_posted(tg):
    draft()
    assert "needs his OK" in decide("change", text=NEW)
    assert tg.to(OWNER)[-1].endswith(NEW) and not tg.to(blog.CHANNEL)
    assert "Not shown" in decide("change", text=NEW + " s3cr3t-value-1")


def test_only_a_turn_he_started_can_post(tg):
    draft()
    assert "NOT POSTED" in decide("approve", version=1, his=False)
    assert "NOT POSTED" in asyncio.run(blog.approve("B1", 1))           # no turn at all
    assert "his own words" in decide("approve", version=1, words=" ")
    assert not tg.to(blog.CHANNEL) and state() == "waiting"


def test_a_lost_answer_from_telegram_does_not_post_twice(tg):
    draft()
    tg.fail = "after"
    assert "Posted exactly" in decide("approve", version=1)
    assert tg.to(blog.CHANNEL) == [TEXT]


def test_unclear_send_is_checked_in_the_channel_before_the_next_try(tg):
    draft()
    tg.fail, tg.fail_read_after = "after", True
    assert "UNCLEAR" in decide("approve", version=1) and state() == "publishing"
    assert "NOT POSTED" in decide("approve", version=1)                 # still can't read: no blind send
    tg.fail, tg.fail_read = None, False
    assert "Posted exactly" in decide("approve", version=1)
    assert tg.to(blog.CHANNEL) == [TEXT]


def test_a_refused_send_can_be_tried_again(tg):
    draft()
    tg.fail = "before"
    assert "NOT POSTED" in decide("approve", version=1) and state() == "waiting"
    tg.fail = None
    decide("approve", version=1)
    assert tg.to(blog.CHANNEL) == [TEXT]


@pytest.mark.parametrize("bad", ["s3cr3t-value-1", "a.b@mail.com", "+998 90 123 45 67", "100.64.0.7", "/home/agents/x",
                                 "node-x.sanjarbek17.uz", "Obod Mahalla", "BH Group", "Привет"])
def test_private_things_and_cyrillic_never_become_a_draft(tg, bad):
    res = draft(f"{TEXT} {bad}")
    assert not res["ok"] and "s3cr3t" not in res["error"] and not tg.sent


def test_ordinary_numbers_and_words_are_fine(tg):
    assert draft(TEXT + " 72 ta sahna, 2026-12-31, versiya 1.2.3, maktab va madaniyat.")["ok"]


def test_the_same_draft_or_an_unasked_version_is_refused(tg):
    draft()
    assert not draft()["ok"] and not draft(NEW, ref="B1")["ok"] and not draft(NEW, ref="B9")["ok"]
    assert len(tg.sent) == 1


def test_twice_a_week_and_never_twice_for_a_slot(tg):
    def at(d, h):
        return asyncio.run(blog.tick(datetime(2027, 1, d, h, tzinfo=blog.TZ)))
    assert at(1, 22) == ""                                              # the first start waits for the next slot
    assert at(5, 9) == ""
    assert at(5, 10) and at(5, 10) == "" and at(7, 12) == ""            # Tuesday; a restart reads the same file
    assert at(9, 3)                                                     # Jarvis was down on Friday: made up once
    assert [t.title for t in localboard.tickets("Blog")] == ["Blog post idea for 2027-01-05", "Blog post idea for 2027-01-08"]
    data = blog.load()
    data["last_slot"] = "2027-01-05"                                    # died between filing and noting it
    blog._save(data)
    assert at(9, 4) == "" and len(localboard.tickets("Blog")) == 2


def test_two_unanswered_drafts_bring_a_reminder_instead_of_a_third(tg):
    asyncio.run(blog.tick(datetime(2027, 1, 1, 22, tzinfo=blog.TZ)))
    draft(), draft(NEW)
    asyncio.run(blog.tick(datetime(2027, 1, 5, 10, tzinfo=blog.TZ)))
    assert "B1 and B2" in tg.to(OWNER)[-1] and not localboard.tickets("Blog")


def test_a_stopped_project_writes_nothing(tg, monkeypatch):
    asyncio.run(blog.tick(datetime(2027, 1, 1, 22, tzinfo=blog.TZ)))
    monkeypatch.setattr(blog, "project_stopped", lambda p: "he stopped it")
    asyncio.run(blog.tick(datetime(2027, 1, 5, 10, tzinfo=blog.TZ)))
    assert not localboard.tickets("Blog")


def test_the_writing_tickets_are_never_held_back(tg):
    draft()
    d = blog.load()["drafts"]["B1"]
    for body in (blog.idea_text("2027-01-05"), blog.write_text("I1", blog.load()["ideas"]["I1"]),
                 blog.change_text("B1", d, "shorter")):
        assert not showfirst.gate("Blog", "Blog post draft", body)


def test_the_writing_tickets_ask_for_a_useful_post_not_a_story(tg):
    """Sanjar: "are you writing story here? i need blog that viewers benefit from" (ticket ec636e09)."""
    draft()
    write = blog.write_text("I1", blog.load()["ideas"]["I1"])
    for body in (write, blog.change_text("B1", blog.load()["drafts"]["B1"], "shorter")):
        assert "useful to its readers" in body and "steps they can apply" in body
        assert "one or two sentences of proof" in body and "STYLE.md" in body
    assert "It is not a story" in write


def test_the_writing_tickets_follow_the_direction_sanjar_chose(tg):
    """Sanjar: "i like the reliable work from ai agents" (ticket 20a5043f)."""
    draft()
    for body in (blog.idea_text("2027-01-05"), blog.write_text("I1", blog.load()["ideas"]["I1"]),
                 blog.change_text("B1", blog.load()["drafts"]["B1"], "shorter")):
        assert "how to get reliable work out of AI agents" in body


# Sanjar: "make a rule for this project we should debate on the blog we're trying to post" (ticket 20a5043f)

def test_the_schedule_asks_for_an_idea_and_never_for_a_draft(tg):
    asyncio.run(blog.tick(datetime(2027, 1, 1, 22, tzinfo=blog.TZ)))
    asyncio.run(blog.tick(datetime(2027, 1, 5, 10, tzinfo=blog.TZ)))
    t, = localboard.tickets("Blog")
    body = localboard.details(t.ref)["text"]
    assert "scripts/blog.py idea" in body and "--against" in body and "Do not write the post" in body
    assert "blog.py draft" not in body


def test_an_idea_is_shown_to_him_with_the_points_to_debate(tg):
    assert idea()["ok"]
    assert all(v in tg.to(OWNER)[-1] for v in IDEA.values()) and "Blog idea I1" in tg.to(OWNER)[-1]
    assert "I1" in blog.status_line() and IDEA["against"] in blog.listing()
    assert not idea()["ok"] and not idea(title="x", against="")["ok"] and not idea(title="y", why="s3cr3t-value-1")["ok"]
    assert len(tg.sent) == 1 and not localboard.tickets("Blog")


def test_no_draft_is_accepted_before_he_agreed_to_its_idea(tg):
    idea()
    for ref in ("", "I1", "I9"):
        r = draft(idea=ref)
        assert not r["ok"] and "not agreed with Sanjar" in r["error"]
    assert len(tg.sent) == 1 and not blog.load()["drafts"]
    assert "I1 is agreed" in settle("agree", "I1", agreed="yes, for beginners")
    t, = localboard.tickets("Blog")
    body = localboard.details(t.ref)["text"]
    assert t.jarvis == "Queued" and "--idea I1" in body and "yes, for beginners" in body and IDEA["against"] in body
    assert draft(idea="I1")["ok"] and not tg.to(blog.CHANNEL)
    assert not draft(NEW, idea="I1")["ok"]                               # one agreement, one post
    assert decide("approve", version=1) and tg.to(blog.CHANNEL) == [TEXT]      # his OK on the text is still needed


def test_only_his_own_yes_agrees_an_idea(tg):
    idea()
    assert "NOT AGREED" in settle("agree", "I1", his=False, agreed="x")
    assert "NOT AGREED" in asyncio.run(blog.agree_idea("I1", "", "x"))
    assert "his own words" in settle("agree", "I1", words=" ", agreed="x")
    assert "Nothing done" in settle("agree", "I1")                       # what was agreed has to be said
    assert blog.load()["ideas"]["I1"]["status"] == "debating" and not localboard.tickets("Blog")


def test_an_idea_from_the_chat_can_be_agreed_and_a_dropped_one_gets_no_draft(tg):
    assert "I1 is agreed" in settle("agree", title="Two agents check each other", agreed="helps teams")
    assert "that is idea I1" in settle("agree", title="Two agents check each other", agreed="again")
    assert len(localboard.tickets("Blog")) == 1
    assert "Dropped" in settle("drop", "I1") and not draft(idea="I1")["ok"]
    assert "is dropped" in settle("agree", "I1", agreed="x")


def test_a_draft_he_agreed_to_is_written_while_a_report_waits_for_him(tg, monkeypatch, tmp_path):
    monkeypatch.setattr(showfirst, "HELD", tmp_path / "show_first.json")
    showfirst.hold("aaaa1111", "Blog")
    settle("agree", title="t", agreed="x")
    assert localboard.tickets("Blog")[0].jarvis == "Queued"


def test_ideas_he_has_not_answered_hold_back_the_next_one(tg):
    asyncio.run(blog.tick(datetime(2027, 1, 1, 22, tzinfo=blog.TZ)))
    draft(), idea()
    asyncio.run(blog.tick(datetime(2027, 1, 5, 10, tzinfo=blog.TZ)))
    assert "I2 and B1" in tg.to(OWNER)[-1] and not localboard.tickets("Blog")


def test_the_pause_placeholders_still_skip_their_slot(tg):
    asyncio.run(blog.tick(datetime(2027, 1, 1, 22, tzinfo=blog.TZ)))
    localboard.add_ticket("Blog", "Blog post draft for 2027-01-05", "pause", queued=False, status="Dropped")
    assert asyncio.run(blog.tick(datetime(2027, 1, 5, 10, tzinfo=blog.TZ))) == ""
    assert asyncio.run(blog.tick(datetime(2027, 1, 8, 10, tzinfo=blog.TZ)))


def test_a_state_file_from_before_the_ideas_still_works(tg):
    blog.FILE.write_text(json.dumps({"last_slot": "2027-01-01", "seq": 1, "drafts": {"B1": {
        "title": "old", "status": "waiting", "versions": [{"text": TEXT, "at": 0, "message_id": 1}]}}}))
    assert "B1" in blog.listing() and "B1" in blog.status_line() and idea()["ok"]
    assert "Skipped" in decide("skip")


def test_the_outbox_hands_a_draft_in_but_cannot_approve(tg, monkeypatch, tmp_path):
    monkeypatch.setattr(outbox, "OUTBOX", tmp_path / "outbox")
    monkeypatch.setattr(outbox, "PROJECTS_FILE", tmp_path / "none.json")

    async def go(note):
        job = asyncio.create_task(outbox.run(tg, OWNER, on_blog=blog.submit))
        try:
            return await asyncio.to_thread(outbox.send, blog=note, wait=10)
        finally:
            job.cancel()
    assert "B1 version 1" in asyncio.run(go({"action": "draft", "title": "t", "text": TEXT, "idea": agreed_idea()}))["blog"]
    assert TEXT in asyncio.run(go({"action": "list"}))["blog"]
    assert not asyncio.run(go({"action": "approve", "ref": "B1", "version": 1, "text": "x"}))["ok"]
    assert not tg.to(blog.CHANNEL)


TITLE = "Saidov Sanjarbek | Blog"
ID = blog.CHANNEL_ID


@pytest.mark.parametrize("note", [
    *({"text": "x", "to": to} for to in ("sanjarbek1718", "SanjarBek1718", "@sanjarbek1718", " @Sanjarbek1718 ",
                                         "t.me/sanjarbek1718", "https://t.me/Sanjarbek1718/", "https://telegram.me/sanjarbek1718",
                                         ID, -ID, int(f"-100{ID}"), str(ID), f"-100{ID}", TITLE, "https://t.me/+AbCdEf")),
    {"file": "a.png", "caption": "x", "to": "@sanjarbek1718"},
    {"files": ["a.png", "b.png"], "caption": "x", "to": int(f"-100{ID}")},
    {"text": "x", "text_to": "@Sanjarbek1718"}, {"text": "x", "text_to": f"-100{ID}"},
    {"announce": {"chat": "@sanjarbek1718", "text": "x"}},
    {"text": "x", "to": "@someone_else"}, {"text": "x", "to": "Another chat"}, {"text": "x"}], ids=str)
def test_the_outbox_sends_nothing_to_the_channel(monkeypatch, tmp_path, note):
    monkeypatch.setattr(outbox, "OUTBOX", tmp_path / "outbox")
    monkeypatch.setattr(outbox, "PROJECTS_FILE", tmp_path / "none.json")
    sent = []

    class Tg:
        async def get_peer_id(self, to):
            return int(f"-100{ID}") if to in (TITLE, "https://t.me/+AbCdEf") else 77

        async def send_message(self, to, *a, **kw):
            sent.append(to)
            return SimpleNamespace(id=1)

        send_file = send_message

    async def on_text(to, text):
        sent.append(to)
        return "sent"

    async def go():
        job = asyncio.create_task(outbox.run(Tg(), OWNER, on_text=on_text))
        try:
            return await asyncio.to_thread(outbox.wait_done, outbox.drop(note), 10)
        finally:
            job.cancel()
    res = asyncio.run(go())
    if note.get("to") in ("@someone_else", "Another chat") or note == {"text": "x"}:      # everyone else still gets theirs
        assert res["ok"] and sent == [note.get("to") or OWNER]
    else:
        assert not res["ok"] and "scripts/blog.py" in res["error"] and not sent


@pytest.mark.parametrize("to, refused", [
    *((to, True) for to in ("@sanjarbek1718", "https://t.me/Sanjarbek1718", int(f"-100{ID}"), f"-100{ID}", TITLE)),
    *((to, False) for to in ("@someone_else", "Another chat", OWNER))], ids=str)
def test_send_message_without_jarvis_refuses_the_channel_too(monkeypatch, to, refused):
    from scripts import send_message
    sent, closed = [], []

    class Tg:
        def __init__(self, *a):
            pass

        async def connect(self):
            pass

        async def disconnect(self):
            closed.append(True)

        async def is_user_authorized(self):
            return True

        async def get_peer_id(self, name):
            return int(f"-100{ID}") if name == TITLE else 77

        async def send_message(self, to, *a, **kw):
            sent.append(to)
            return SimpleNamespace(id=5)
    monkeypatch.setattr(send_message, "TelegramClient", Tg)
    monkeypatch.setenv("TG_API_ID", "1")
    monkeypatch.setenv("TG_API_HASH", "x")
    monkeypatch.setattr(outbox, "jarvis_running", lambda: False)
    monkeypatch.setattr(send_message.relay, "target_retrying", lambda: False)
    if refused:
        with pytest.raises(SystemExit, match="scripts/blog.py"):
            send_message.send_message(to, "x")
        assert not sent
    else:
        assert send_message.send_message(to, "x") == 5 and sent == [to]
    assert closed == [True]


def test_an_interrupted_post_is_reported(tg):
    draft()
    draft(NEW)
    data = blog.load()
    data["drafts"]["B1"]["status"] = "publishing"           # Jarvis stopped in the middle of posting
    blog._save(data)
    waiting, cut_off = blog.status_line().splitlines()
    assert "B2" in waiting and "B1" not in waiting
    assert "posting was interrupted, check the channel or approve again" in cut_off and "B1" in cut_off
    decide("approve", version=1)
    assert "interrupted" not in blog.status_line() and tg.to(blog.CHANNEL) == [TEXT]


def test_groups_and_guests_have_no_blog_tools():
    for source in ("Group", "Guest"):
        assert not [t.name for t in asyncio.run(tools.make_server(source).list_tools()) if "blog" in t.name]


def test_an_unreadable_state_file_is_reported_and_not_overwritten(tg):
    blog.FILE.write_text("{broken")
    assert "can't be read" in blog.status_line()
    with pytest.raises(ValueError):
        draft()
    assert blog.FILE.read_text() == "{broken" and not tg.sent
