"""An app chat must not get another chat's exchanges as memory (ticket 33f95b67)."""
import asyncio

from core import memory

A, B = "app:926922a06244", "app:452398a2f51d"
ITEMS = [
    {"id": "a1", "ts": 1.0, "kind": "chat", "source": A, "thread": "ta", "text": "Sanjar: the Kia comes from its own lane\nJarvis: fix queued"},
    {"id": "b1", "ts": 2.0, "kind": "chat", "source": B, "thread": "tb", "text": "Sanjar: build the crash-video analysis skill\nJarvis: the skill is built"},
    {"id": "f1", "ts": 3.0, "kind": "fact", "source": "brain", "thread": "tb", "text": "Fact: the skill lives in skills/crash"},
]


def _setup(monkeypatch):
    async def fake_search(q, k=4):          # "is it done?" matches the other chat's exchange best
        return [(0.95, ITEMS[1]), (0.9, ITEMS[0]), (0.85, ITEMS[2])][:k]
    monkeypatch.setattr(memory, "search", fake_search)
    monkeypatch.setattr(memory, "_load", lambda: ITEMS)
    monkeypatch.setattr(memory, "_threads", lambda: {"ta": {"label": "A", "related": []}, "tb": {"label": "B", "related": []}})


def test_is_it_done_gets_own_chat_not_the_other(monkeypatch):
    _setup(monkeypatch)
    ctx_a = asyncio.run(memory.context_for("is it done?", origin=A))
    assert "Kia" in ctx_a and "crash-video analysis skill" not in ctx_a
    ctx_b = asyncio.run(memory.context_for("is it done?", origin=B))
    assert "crash-video analysis skill" in ctx_b and "Kia" not in ctx_b


def test_no_origin_sees_everything(monkeypatch):
    _setup(monkeypatch)
    assert "skill is built" in asyncio.run(memory.context_for("is it done?"))


def test_log_exchange_tags_source(monkeypatch):
    got = {}
    async def fake_add(text, kind, source="", thread="", said=""):
        got.update(kind=kind, source=source)
    monkeypatch.setattr(memory, "add", fake_add)
    asyncio.run(memory.log_exchange("chat", "hi", "yo", source=A))
    assert got == {"kind": "chat", "source": A}


def test_untagged_old_chat_items_left_out_of_app_chat(monkeypatch):
    old = {"id": "o1", "ts": 0.5, "kind": "chat", "source": "", "thread": "to", "text": "Sanjar: old\nJarvis: old work"}
    async def fake_search(q, k=4):
        return [(0.95, old)]
    monkeypatch.setattr(memory, "search", fake_search)
    monkeypatch.setattr(memory, "_load", lambda: [old])
    monkeypatch.setattr(memory, "_threads", lambda: {"to": {"label": "O", "related": []}})
    assert asyncio.run(memory.context_for("is it done?", origin=A)) == ""
    assert "old work" in asyncio.run(memory.context_for("is it done?"))


def test_linked_fact_and_call_from_other_chat_thread(monkeypatch):
    items = ITEMS + [{"id": "c1", "ts": 4.0, "kind": "call", "source": "call.txt", "thread": "tb", "text": "(call x) the crash skill is ready"}]
    async def fake_search(q, k=4):
        return [(0.95, items[3]), (0.9, items[2])][:k]       # call and fact of B's thread match
    monkeypatch.setattr(memory, "search", fake_search)
    monkeypatch.setattr(memory, "_load", lambda: items)
    monkeypatch.setattr(memory, "_threads", lambda: {"ta": {"label": "A", "related": []}, "tb": {"label": "Crash work", "related": []}})
    ctx = asyncio.run(memory.context_for("is it done?", origin=A))
    assert "skills/crash" in ctx                              # lasting fact stays
    assert "Crash work" not in ctx and "skill is ready" not in ctx and "skill is built" not in ctx
    full = asyncio.run(memory.context_for("is it done?"))      # no origin: unchanged
    assert "Crash work" in full and "skill is ready" in full


def test_thread_mixing_own_and_foreign_keeps_own_exchange_and_fact(monkeypatch):
    items = [
        {"id": "m1", "ts": 1.0, "kind": "chat", "source": A, "thread": "tm", "text": "Sanjar: Kia lane\nJarvis: Kia noted"},
        {"id": "m2", "ts": 2.0, "kind": "chat", "source": B, "thread": "tm", "text": "Sanjar: crash skill\nJarvis: crash built"},
        {"id": "m3", "ts": 3.0, "kind": "fact", "source": "brain", "thread": "tm", "text": "Fact: lives in skills/crash"},
        {"id": "m4", "ts": 4.0, "kind": "call", "source": "c.txt", "thread": "tm", "text": "(call) crash ready"},
    ]
    async def fake_search(q, k=4):
        return [(0.95, items[0])]
    monkeypatch.setattr(memory, "search", fake_search)
    monkeypatch.setattr(memory, "_load", lambda: items)
    monkeypatch.setattr(memory, "_threads", lambda: {"tm": {"label": "Mixed work", "related": []}})
    ctx = asyncio.run(memory.context_for("Kia?", origin=A))
    assert "Kia noted" in ctx and "skills/crash" in ctx
    assert "crash built" not in ctx and "crash ready" not in ctx and "Mixed work" not in ctx


def test_long_thread_trimmed_foreign_exchange_still_hides_label_and_calls(monkeypatch):
    items = [{"id": "x0", "ts": 0.0, "kind": "chat", "source": B, "thread": "tl", "text": "Sanjar: crash skill\nJarvis: crash built"}]
    items += [{"id": f"x{i}", "ts": float(i), "kind": "call", "source": "c.txt", "thread": "tl", "text": f"(call) step {i}"} for i in range(1, 9)]
    items.append({"id": "xf", "ts": 20.0, "kind": "fact", "source": "brain", "thread": "tl", "text": "Fact: lasting thing"})
    async def fake_search(q, k=4):
        return [(0.95, items[-1])]       # the hit is the newest; the foreign exchange is trimmed out
    monkeypatch.setattr(memory, "search", fake_search)
    monkeypatch.setattr(memory, "_load", lambda: items)
    monkeypatch.setattr(memory, "_threads", lambda: {"tl": {"label": "Long crash", "related": []}})
    ctx = asyncio.run(memory.context_for("lasting?", origin=A))
    assert "lasting thing" in ctx
    assert "Long crash" not in ctx and "step" not in ctx and "crash built" not in ctx
