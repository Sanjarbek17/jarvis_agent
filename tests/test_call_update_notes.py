"""Ticket eb28f7eb: a runner [UPDATE] on a live call never speaks Jarvis's working notes (text before a tool call)."""
import asyncio

import jarvis
from core.brain import TOOL_BREAK


class FakeBrain:
    def __init__(self, chunks):
        self.chunks = chunks

    async def ask(self, text):
        for c in self.chunks:
            yield c


class FakeMouth:
    def __init__(self):
        self.said = []

    def say(self, s):
        self.said.append(s)


def run(text, chunks):
    c = jarvis.Call.__new__(jarvis.Call)
    c.brain, c.mouth, c.turn_id, c.transcript = FakeBrain(chunks), FakeMouth(), 0, []
    c.turns = asyncio.Queue()

    async def go():
        c.turns.put_nowait(text)
        t = asyncio.create_task(c._think())
        for _ in range(20):
            await asyncio.sleep(0)
        t.cancel()
    asyncio.run(go())
    return c.mouth.said


UPD = '[UPDATE] ticket x "t" (p) is done: ok'


def test_note_then_no_reply_is_silent():
    assert run(UPD, ["Let me check the ticket.", TOOL_BREAK, "NO_REPLY"]) == []


def test_note_then_message_speaks_only_message():
    assert run(UPD, ["Checking now.", TOOL_BREAK, "The build is done, sir."]) == ["The build is done, sir."]


def test_his_own_speech_unchanged():
    out = run("what's up", ["Let me look.", TOOL_BREAK, "All good."])
    assert out == ["Let me look.", "All good."] or "".join(out).count("All good.") == 1 and "Let me look." in "".join(out)
