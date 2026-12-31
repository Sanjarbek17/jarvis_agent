"""Ticket f4f11c38: ticket messages and talk about a project land in that project's chat, not General."""
import ast
import asyncio
import logging
from types import SimpleNamespace as NS

import pytest

from core import appserver, localboard, origin, reports, tools


@pytest.fixture
def chats(tmp_path, monkeypatch):
    monkeypatch.setattr(appserver, "CHATS", tmp_path / "chats")
    monkeypatch.setattr(appserver, "IMAGES", tmp_path / "images")
    monkeypatch.setattr(appserver, "find_project", lambda n: next(
        (p for p in ("General", "Code Learning", "Theater", "Jarvis") if p.lower() == n.strip().lower()), ""))


def test_news_goes_to_the_projects_latest_chat(chats):
    general = appserver.new_chat("General", "lessons")
    old = appserver.new_chat("Code Learning", "old")
    new = appserver.new_chat("Code Learning", "newer")
    assert appserver.project_chat("Code Learning", general["id"]) == new["id"]       # asked in General
    assert appserver.project_chat("Code Learning", old["id"]) == old["id"]           # asked in one of its chats
    assert appserver.project_chat("Code Learning") == new["id"]                      # asked on Telegram
    assert appserver.project_chat("General", general["id"]) == general["id"]


def test_a_project_without_chats_gets_one(chats):
    cid = appserver.project_chat("Theater")
    chat = appserver.load_chat(cid)
    assert chat["project"] == "Theater" and chat["title"] == "Theater updates"
    assert appserver.project_chat("Theater") == cid                                 # reused next time


def test_unknown_project_keeps_the_asking_chat(chats):
    assert appserver.project_chat("Nope", "abc") == "abc" and appserver.project_chat("Nope") == ""


def test_a_general_chat_about_one_project_moves_there(chats):
    chat = appserver.new_chat("General", "lessons")
    assert appserver.follow_ticket(chat["id"], "Code Learning") == "Code Learning"
    assert appserver.load_chat(chat["id"])["project"] == "Code Learning"
    assert appserver.follow_ticket(chat["id"], "Code Learning") == ""               # already there


def test_a_general_chat_about_several_projects_stays(chats):
    chat = appserver.new_chat("General", "mixed")
    appserver.follow_ticket(chat["id"], "Theater")
    appserver.move_chat(chat["id"], "General")                                       # he moved it back
    assert appserver.follow_ticket(chat["id"], "Code Learning") == ""
    assert appserver.load_chat(chat["id"])["project"] == "General"


def test_updates_and_project_chats_never_move(chats):
    appserver.push("hello")                                                          # creates Updates
    assert appserver.follow_ticket(appserver.UPDATES, "Theater") == ""
    theater = appserver.new_chat("Theater", "t")
    assert appserver.follow_ticket(theater["id"], "Code Learning") == ""
    assert appserver.load_chat(theater["id"])["project"] == "Theater"


def test_tool_says_the_chat_moved(chats):
    chat = appserver.new_chat("General", "lessons")
    assert "moved under Code Learning" in tools._followed({"channel": "app", "chat": chat["id"]}, "Code Learning")
    assert tools._followed({}, "Code Learning") == ""                                # Telegram: nothing to move


def _jarvis(names, **g):
    src = open("jarvis.py").read()
    keep = [n for n in ast.parse(src).body if (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names)
            or (isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") in ("REPORT_PROMPT", "MUST_TELL", "MUST_TELL_DONE"))]
    exec(compile(ast.Module(keep, []), "jarvis.py", "exec"), g)
    return g


def run_notify(monkeypatch, asked: str, record: bool = True):
    telegram, app = [], []

    async def send(tg, to, text, **kw):
        telegram.append(text)

    async def reply(t):
        return "The lessons fix is done, sir."

    async def no_photos(*a):
        pass

    g = _jarvis({"relay", "notify", "relay_durably", "asked_by_him"}, reports=reports, localboard=localboard, chat=NS(final_reply=reply), tg=None, OWNER_ID=1, is_silent=lambda t: False,
                appserver=appserver, origin=origin, call=None, Runner=NS(from_sanjar=lambda r: False),
                tgfmt=NS(send=send, md=lambda t: t), app_push=lambda t, c="", ph=(): app.append(c),
                send_photos=no_photos, log=logging.getLogger(), asyncio=asyncio, Path=__import__("pathlib").Path, Ticket=object)
    if record:
        origin.set("cl-1", {"channel": "app", "chat": asked} if asked else {})

    async def go():
        await g["notify"](NS(ref="cl-1", title="Fix lessons", project="Code Learning"), "done", "ok", [])
        await asyncio.sleep(0.05)

    asyncio.run(go())
    return telegram, app


def test_asked_in_general_the_result_goes_to_the_projects_chat(chats, monkeypatch):
    general = appserver.new_chat("General", "lessons")
    project = appserver.new_chat("Code Learning", "lessons")
    telegram, app = run_notify(monkeypatch, general["id"])
    assert app == [project["id"]] and telegram == []


def test_asked_on_telegram_it_goes_to_telegram_and_the_projects_chat(chats, monkeypatch):
    project = appserver.new_chat("Code Learning", "lessons")
    for asked in ("", appserver.UPDATES):                                            # Telegram, or Updates (= Telegram)
        telegram, app = run_notify(monkeypatch, asked)
        assert telegram == ["The lessons fix is done, sir."] and app == [project["id"]]


def test_asked_in_the_projects_own_chat_stays_there(chats, monkeypatch):
    appserver.new_chat("Code Learning", "newer one")
    asked = appserver.new_chat("Code Learning", "where he asked")
    appserver.new_chat("Code Learning", "newest")
    telegram, app = run_notify(monkeypatch, asked["id"])
    assert app == [asked["id"]] and telegram == []


def test_asked_in_another_projects_chat_stays_there(chats, monkeypatch):
    """Ticket b37349c8: a Code Learning ticket asked from a Theater chat reported into Code Learning's newest
    chat, an unrelated conversation, instead of the chat he asked in."""
    asked = appserver.new_chat("Theater", "where he asked")
    appserver.new_chat("Code Learning", "unrelated talk")
    assert appserver.project_chat("Code Learning", asked["id"]) == asked["id"]
    telegram, app = run_notify(monkeypatch, asked["id"])
    assert app == [asked["id"]] and telegram == []


def test_jarvis_answering_the_ticket_itself_keeps_the_asking_chat(chats, monkeypatch):
    """Ticket 484828da (aet-54): asked in one AI English Teacher chat, Jarvis answered its question itself
    (answer_task with no app header), and the result went to the project's other, newer chat."""
    asked = appserver.new_chat("Code Learning", "where he asked")
    origin.set("cl-1", {"channel": "app", "chat": asked["id"]})
    newer = appserver.new_chat("Code Learning", "another chat, used later")
    card = NS(ref="cl-1", title="Fix lessons", project="Code Learning", page_id="p1")

    async def find(ref):
        return card

    async def nothing(*a, **kw):
        pass

    monkeypatch.setattr(tools.board, "find", find)
    monkeypatch.setattr(tools.board, "append_log", nothing)
    monkeypatch.setattr(tools.board, "update", nothing)
    for source in ("Telegram", "Selfcheck"):                    # the brain's own calls carry no app chat
        asyncio.run(tools.make_server(source).call_tool("answer_task", {"ticket_ref": "cl-1", "answer": "yes"}))
        assert origin.get("cl-1")["chat"] == asked["id"]
    telegram, app = run_notify(monkeypatch, "", record=False)
    assert app == [asked["id"]] and newer["id"] not in app and telegram == []


def test_projects_in_a_report(monkeypatch):
    monkeypatch.setattr(appserver, "reload_projects", lambda: None)
    monkeypatch.setattr(appserver, "PROJECTS", {"Audiobook": {}, "Piano": {}, "Jarvis": {}})
    stuck = "⏸ Stuck\n1 ticket In Progress with nobody working on it.\nDetails\n• ab-7 Audiobook · Narrate · — untouched 5 h, Jarvis Working"
    assert appserver.projects_in(stuck) == ["Audiobook"]
    assert appserver.projects_in("Ticket pi-1 [Piano] \"Tiles\" is done.") == ["Piano"]
    assert sorted(appserver.projects_in("Details\n• ab-7 Audiobook · a — 5 h\n• pi-2 Piano · b — 6 h")) == ["Audiobook", "Piano"]


def run_report(report: str):
    app = []

    async def send(tg, to, text, **kw):
        pass

    async def reply(t):
        return "Audiobook ticket is stuck, sir."

    async def no_photos(*a):
        pass

    g = _jarvis({"relay"}, reports=reports, chat=NS(final_reply=reply), tg=None, OWNER_ID=1, is_silent=lambda t: False,
                appserver=appserver, tgfmt=NS(send=send, md=lambda t: t), app_push=lambda t, c="", ph=(): app.append(c),
                send_photos=no_photos, log=logging.getLogger(), asyncio=asyncio, Path=__import__("pathlib").Path)
    asyncio.run(g["relay"](report))
    return app


def test_stuck_report_goes_to_its_projects_chat(chats, monkeypatch):
    appserver.new_chat("General", "talk")
    theater = appserver.new_chat("Theater", "t")
    monkeypatch.setattr(appserver, "reload_projects", lambda: None)
    monkeypatch.setattr(appserver, "PROJECTS", {"Theater": {}, "Code Learning": {}})
    assert run_report("Stuck\nDetails\n• th-1 Theater · Scene — untouched 5 h") == [theater["id"]]


def test_report_about_several_projects_is_not_lumped(chats, monkeypatch):
    appserver.new_chat("Theater", "t")
    appserver.new_chat("Code Learning", "c")
    monkeypatch.setattr(appserver, "reload_projects", lambda: None)
    monkeypatch.setattr(appserver, "PROJECTS", {"Theater": {}, "Code Learning": {}})
    assert run_report("Stuck\nDetails\n• th-1 Theater · Scene — 5 h\n• cl-2 Code Learning · X — 6 h") == [""]


def test_file_captioned_with_a_project_goes_to_its_chat(chats, monkeypatch, tmp_path):
    monkeypatch.setattr(appserver, "reload_projects", lambda: None)
    monkeypatch.setattr(appserver, "PROJECTS", {"Visualization": {}})
    monkeypatch.setattr(appserver, "find_project", lambda n: "Visualization" if n.lower() == "visualization" else "")
    pic = tmp_path / "a.png"
    pic.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 20)
    monkeypatch.setattr(appserver, "save_images", lambda p: [])
    asyncio.run(appserver.push_file(pic, "Visualization: 60 second proof video"))
    chat = appserver.chats_of("Visualization")
    assert len(chat) == 1 and appserver.load_chat(chat[0]["id"])["messages"][-1]["text"].startswith("Visualization:")


def test_jarvis_own_news_goes_to_updates_and_new_project_chat_stays(chats):
    old = appserver.new_chat("Jarvis", "Some talk")
    assert appserver.project_chat("Jarvis") == ""            # restart news: Updates, no conversation
    assert appserver.project_chat("Jarvis", old["id"]) == old["id"]
    g = appserver.new_chat("General", "Body")
    appserver.move_chat(g["id"], "Body Tracking", when_created=True)
    assert appserver.follow_ticket(g["id"], "Jarvis") == ""  # its setup ticket sits on Jarvis's board
    assert appserver.load_chat(g["id"])["project"] == "General"
