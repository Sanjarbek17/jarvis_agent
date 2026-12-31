"""Ticket 00cdb662: the end of a builder-critic loop always reaches Sanjar."""
from types import SimpleNamespace as T

from core import reports


def card(title, ref="a1"):
    return T(ref=ref, title=title, jarvis="Working")


def test_loop_end_without_open_sibling():
    c = card("[BC Loop piano R3/5] Critic: test & review x")
    assert reports.is_loop_end(c, [c])


def test_revise_has_next_builder_so_stays_quiet():
    c = card("[BC Loop piano R1/5] Critic: test & review x")
    nxt = T(ref="b2", title="[BC Loop piano R2/5] Builder: fix", jarvis="Queued")
    assert not reports.is_loop_end(c, [c, nxt])


def test_other_loop_sibling_does_not_count_and_plain_ticket_is_not_loop():
    c = card("[BC Loop piano R3/5] Critic: x")
    other = T(ref="z", title="[BC Loop other R1/5] Builder", jarvis="Queued")
    assert reports.is_loop_end(c, [c, other])
    assert not reports.is_loop_end(card("Fix a bug"), [])


def test_pending_survives_until_cleared(tmp_path, monkeypatch):
    monkeypatch.setattr(reports, "PENDING", tmp_path / "p")
    reports.save("a1", {"report": "x", "must": True})
    assert reports.pending() == [("a1", {"report": "x", "must": True})]
    reports.clear("a1")
    assert reports.pending() == []


def test_moved_on_report_is_dropped_and_current_one_sent_once(tmp_path, monkeypatch):
    """Ticket 67618cb8: a saved failed/needs-me report is not re-sent once its ticket moved on; a current one is, once."""
    import asyncio
    import jarvis
    monkeypatch.setattr(reports, "PENDING", tmp_path / "p")
    reports.save("old1", {"report": 'Ticket old1 [P] "t" is failed.\nx', "must": True})
    reports.save("old2", {"report": 'Ticket old2 [P] "t" is needs me.\nx', "must": True})
    reports.save("cur", {"report": 'Ticket cur [P] "t" is needs me.\nx', "must": True})
    cards = {"old1": T(ref="old1", status="Done", jarvis="Done"), "old2": T(ref="old2", status="In progress", jarvis="Queued"),
             "cur": T(ref="cur", status="In progress", jarvis="Needs me")}
    monkeypatch.setattr(jarvis.localboard, "get", lambda r: cards.get(r))
    sent = []

    async def fake_relay(photos=(), **a):
        sent.append(a["report"])
    monkeypatch.setattr(jarvis, "relay", fake_relay)
    asyncio.run(jarvis.resend_pending_reports())
    assert len(sent) == 1 and "cur" in sent[0]
    assert reports.pending() == []
    asyncio.run(jarvis.resend_pending_reports())      # a second restart: nothing left to send
    assert len(sent) == 1


def test_still_current_reads_kind_not_the_title(ticket_f2a45b62=None):
    from types import SimpleNamespace as NS
    from core import reports
    rep = 'Ticket abc [P] "X is failed." is done.\nok'
    done = NS(jarvis="Idle", status="Done")
    assert reports.still_current({"report": rep, "kind": "done"}, done)
    # a report saved before "kind" existed still uses the first-line fallback
    assert reports.still_current({"report": 'Ticket abc [P] "T" is failed.\nx'}, NS(jarvis="Failed", status="Done"))
    assert not reports.still_current({"report": 'Ticket abc [P] "T" is failed.\nx'}, done)
    assert not reports.still_current({"report": rep, "kind": "needs_me"}, done)
