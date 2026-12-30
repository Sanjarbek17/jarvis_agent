"""Ticket 4261babc: send_text texts from Jarvis's own account, and returns the matches instead of guessing."""
import asyncio
from types import SimpleNamespace as NS

import jarvis


def u(i, first, username=""):
    return NS(id=i, first_name=first, last_name="", username=username, bot=False)


class TG:
    def __init__(self): self.sent = []
    async def send_message(self, who, text):
        self.sent.append((who.id, text)); return NS(id=900 + len(self.sent))


def run(monkeypatch, people, q):
    tg = TG()
    async def fp(query): return people
    monkeypatch.setattr(jarvis, "tg", tg)
    monkeypatch.setattr(jarvis, "find_people", fp)
    return tg, asyncio.run(jarvis.send_text(q, "salom"))


def test_one_match_is_sent(monkeypatch):
    tg, out = run(monkeypatch, ([u(5, "Noila Opa", "Prinsessa_1173")], []), "Noila")
    assert tg.sent == [(5, "salom")] and "message id 901" in out


def test_several_matches_are_returned_not_sent(monkeypatch):
    tg, out = run(monkeypatch, ([u(5, "Ammam A"), u(6, "Ammam B")], []), "Ammam")
    assert tg.sent == [] and "nothing sent" in out and "id 5" in out and "id 6" in out


def test_no_match_sends_nothing(monkeypatch):
    tg, out = run(monkeypatch, ([], []), "Nobody")
    assert tg.sent == [] and "No contact" in out


def test_outbox_text_to_goes_through_the_resolver(monkeypatch, tmp_path):
    from core import outbox
    monkeypatch.setattr(outbox, "OUTBOX", tmp_path)
    seen = []

    async def on_text(who, text):
        seen.append((who, text)); return "Sent to X, message id 5."

    async def go():
        t = asyncio.create_task(outbox.run(None, 1, on_text=on_text))
        name = outbox.drop({"text_to": "Noila", "text": "salom"})
        for _ in range(20):
            await asyncio.sleep(0.2)
            if (r := outbox.result_of(name)) is not None:
                break
        t.cancel()
        return r
    r = asyncio.run(go())
    assert seen == [("Noila", "salom")] and r == {"ok": True, "reply": "Sent to X, message id 5."}
