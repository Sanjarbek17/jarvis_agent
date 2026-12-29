"""Ticket 0960b065: a status question about the Instagram projects gets numbers read right now, in code."""
import asyncio
import json
import subprocess
import time

from core import appserver, livestats


def test_spots_status_questions_in_three_languages():
    for t in ("status", "holati qanday?", "nechta ko'rish bor", "сколько просмотров", "how many followers"):
        assert livestats.is_status(t), t
    assert not livestats.is_status("make the next reel about roundabouts")


def test_which_project_a_message_is_about():
    assert livestats.projects_of("haydovchi status") == ["Haydovchi darslari"]
    assert livestats.projects_of("english channel views") == ["Instagram Channels"]
    assert livestats.projects_of("rust channel views") == ["Haydovchi darslari"]    # renamed (ticket cfae00ff)
    assert livestats.projects_of("instagram status") == list(livestats.PROJECTS)
    assert livestats.projects_of("taxi app status") == []


def test_labels_say_live_or_how_old(monkeypatch):
    monkeypatch.setattr(livestats, "last_check", lambda: None)
    acc = [{"account": "haydovchi_darslari", "followers": 272, "reels": [{"url": "u1", "views": 57}]}]
    fresh = livestats.text({"project": "Haydovchi darslari", "at": time.time() - 60, "accounts": acc})
    old = livestats.text({"project": "Haydovchi darslari", "at": time.time() - 3600 * 10, "accounts": acc})
    assert "LIVE from Instagram" in fresh and "272 followers" in fresh and "57" in fresh
    assert "NOT LIVE" in old and "10 h" in old


def test_a_reading_is_reused_for_15_minutes_then_read_again(monkeypatch, tmp_path):
    monkeypatch.setattr(livestats, "CACHE", tmp_path / "live.json")
    monkeypatch.setattr(livestats, "accounts", lambda p: [{"account": "a", "profile": "x", "own": True}])
    runs = []

    async def one(acc, sem):
        runs.append(1)
        return {"account": "a", "followers": len(runs), "reels": []}

    monkeypatch.setattr(livestats, "_one", one)
    asyncio.run(livestats.fetch("Instagram Channels"))
    asyncio.run(livestats.fetch("Instagram Channels"))
    assert len(runs) == 1
    data = livestats._load()
    data["Instagram Channels"]["at"] -= livestats.MAX_AGE + 1
    livestats.CACHE.write_text(__import__("json").dumps(data))
    assert asyncio.run(livestats.fetch("Instagram Channels"))["accounts"][0]["followers"] == 2


def test_app_status_question_reaches_the_brain_with_live_numbers(tmp_path, monkeypatch):
    monkeypatch.setattr(appserver, "CHATS", tmp_path / "chats")
    monkeypatch.setattr(appserver, "_brains", {})
    asked, fetched = [], []

    class Brain:
        session_id = "s"

        async def reply(self, text):
            asked.append(text)
            return "ok"

    async def fetch(project, max_age=livestats.MAX_AGE):
        fetched.append(project)
        return {"project": project, "at": time.time(), "accounts": [{"account": "haydovchi_darslari", "followers": 300, "reels": []}]}

    monkeypatch.setattr(appserver, "_brain", lambda c: Brain())
    monkeypatch.setattr(livestats, "fetch", fetch)
    monkeypatch.setattr(livestats, "last_check", lambda: None)
    chat = appserver.new_chat("Haydovchi darslari", "s")
    asyncio.run(appserver.ask(chat, "status"))
    assert fetched == ["Haydovchi darslari"] and "[LIVE STATS" in asked[0] and "300 followers" in asked[0]
    asyncio.run(appserver.ask(appserver.load_chat(chat["id"]), "make tomorrow's reel about roundabouts"))
    assert fetched == ["Haydovchi darslari"] and "[LIVE STATS" not in asked[1]     # not a status question


def test_an_old_check_file_is_only_shown_with_its_age(monkeypatch):
    monkeypatch.setattr(livestats, "last_check", lambda: {"at": time.time() - 3600 * 9, "data": {"reels": [
        {"first_line": "Svetofor", "likes": 101, "saves": 18, "shares": 12}]}})
    t = livestats.text({"project": "Haydovchi darslari", "at": time.time(), "accounts": []})
    assert "Older, only for likes" in t and "9 h" in t


def test_empty_reading_is_a_failure_not_a_header(monkeypatch, tmp_path):
    monkeypatch.setattr(livestats, "CACHE", tmp_path / "live.json")

    async def none(project):
        return [], "Mac is offline"

    monkeypatch.setattr(livestats, "accounts_anywhere", none)
    res = asyncio.run(livestats.fetch("Instagram Channels"))
    t = livestats.text(res)
    assert "COULD NOT BE READ" in t and "Mac is offline" in t and "LIVE from" not in t
    assert not livestats.CACHE.exists()


def test_retired_account_is_never_listed(monkeypatch, tmp_path):
    ch = tmp_path / "instagram_channels"
    (ch / "accounts" / "books-chrome").mkdir(parents=True)
    (ch / "accounts" / "english-chrome").mkdir()
    (ch / "channels.json").write_text('{"books": {"username": "read.classics.daily"}, "english": {"username": "inglizcha.oson.qoida"}}')
    monkeypatch.setattr(livestats, "CHANNELS", ch)
    assert [a["account"] for a in livestats.accounts("Instagram Channels")] == ["inglizcha.oson.qoida"]


def _no_channels(monkeypatch, tmp_path, channels="{}"):
    ch = tmp_path / "instagram_channels"
    ch.mkdir()
    (ch / "channels.json").write_text(channels)
    monkeypatch.setattr(livestats, "CHANNELS", ch)
    monkeypatch.setattr(livestats, "CACHE", tmp_path / "live.json")


def test_no_active_channels_is_said_and_is_not_a_failure(monkeypatch, tmp_path):
    """Every Instagram Channels account is retired (ticket f1a45aa4)."""
    _no_channels(monkeypatch, tmp_path)
    brief, report = asyncio.run(livestats.live_for("Instagram Channels", "status"))
    assert "no active channels" in brief and "COULD NOT BE READ" not in brief and "LIVE from" not in brief
    assert report["about"] == ["Instagram Channels"]


def test_a_broken_channel_list_is_still_a_failure(monkeypatch, tmp_path):
    _no_channels(monkeypatch, tmp_path, "{broken")
    monkeypatch.setattr(livestats, "IS_MAC", True)
    t = livestats.text(asyncio.run(livestats.fetch("Instagram Channels")))
    assert "COULD NOT BE READ" in t and "no active channels" not in t


def test_satira_hears_from_the_mac_that_no_channel_is_active(monkeypatch, tmp_path):
    from core import maclink
    monkeypatch.setattr(livestats, "CHANNELS", tmp_path / "not-here")
    monkeypatch.setattr(livestats, "CACHE", tmp_path / "live.json")
    monkeypatch.setattr(livestats, "IS_MAC", False)
    answer = {"ok": True, "result": [], "none_active": True}

    async def available(fresh=False):
        return True

    async def call(op, timeout=60, **args):
        return answer

    monkeypatch.setattr(maclink, "available", available)
    monkeypatch.setattr(maclink, "call", call)
    assert "no active channels" in livestats.text(asyncio.run(livestats.fetch("Instagram Channels")))
    answer["none_active"] = False
    assert "COULD NOT BE READ" in livestats.text(asyncio.run(livestats.fetch("Instagram Channels")))


def test_haydovchi_without_profile_has_no_accounts(tmp_path, monkeypatch):
    monkeypatch.setattr(livestats, "HAYDOVCHI", tmp_path)
    assert livestats.accounts("Haydovchi darslari") == []
    (tmp_path / "posting" / "chrome-profile").mkdir(parents=True)
    assert [a["account"] for a in livestats.accounts("Haydovchi darslari")] == ["haydovchi_darslari"]


def test_followers_are_read_from_the_header_and_never_guessed():
    """Header texts as Instagram shows them; the 0 one is @inglizcha.oson.qoida's (ticket 5c125e89)."""
    headers = {"inglizcha.oson.qoida\n0 followers\n0 following": 0, "x\n1 follower\n2 following": 1,
               "x\n5 followers": 5, "x\n1,234 followers": 1234, "x\n4.9K followers": 4900, "x\n1.2M followers": 1200000,
               "x\n0 following": None, "x\nfollowers": None, "": None}
    code = (f"import {{followers}} from {json.dumps((livestats.HERE / 'scripts' / 'ig_parse.mjs').as_uri())};"
            f"console.log(JSON.stringify({json.dumps(list(headers))}.map(followers)))")
    r = subprocess.run([livestats.NODE, "--input-type=module", "-e", code], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == list(headers.values())


def test_unreadable_count_is_said_and_a_real_zero_is_shown():
    def line(n):
        return livestats.text({"project": "Instagram Channels", "at": time.time(),
                               "accounts": [{"account": "a", "followers": n, "reels": []}]})
    assert "0 followers" in line(0)
    assert "follower count unreadable" in line(None) and "None" not in line(None) and "0 followers" not in line(None)
