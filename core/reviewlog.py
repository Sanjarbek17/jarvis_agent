"""History of the Code Reviewer's finished reviews, for the app and the website (ticket 14a4ca39).

The board keeps only the last 1900 characters of a ticket's result, so the runner saves each finished automatic review's
FULL report here (STATE/reviews/<ref>.json) the moment it is Done. Reviews that finished before this existed are read
back from the board's note and log (the end of the report, with its VERDICT) and flagged `partial`.
"""
import json
import logging
import re
import time

from . import autoreview, localboard
from .config import STATE

log = logging.getLogger("jarvis.reviewlog")
DIR = STATE / "reviews"
CUT = 1490          # the board kept at most this much of an older report: a text this long was cut short
_TITLE = re.compile(r"^(Review|Check the fix):\s*", re.I)
_BULLET = re.compile(r"^\s*[-*]\s+\S", re.M)


def _summary(ref: str, project: str, title: str, kind: str, of: str, at: float, report: str, partial: bool) -> dict:
    v, findings = autoreview.verdict(report)
    n = len(_BULLET.findall(findings)) if v == "problems" else 0
    shown = title
    while _TITLE.match(shown):                     # "Check the fix: Fix review findings: Review: X" -> X
        shown = _TITLE.sub("", shown, 1)
        shown = re.sub(r"^Fix review findings:\s*", "", shown, flags=re.I)
    return {"ref": ref, "project": project, "title": shown or title, "kind": kind, "of": of, "at": at,
            "result": v or "unknown", "findings": n, "partial": partial}


def record(card, result: str) -> None:
    """Save a finished automatic review's full report. Called by the runner when a review/check ticket is Done."""
    k = autoreview.kind(card.ref)
    if k not in ("review", "check"):
        return
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        of = autoreview._load()["tickets"].get(card.ref, {}).get("of", "")
        d = _summary(card.ref, card.project, card.title, k, of, time.time(), result, False)
        d["report"] = result
        tmp = DIR / f"{card.ref}.tmp"
        tmp.write_text(json.dumps(d))
        tmp.replace(DIR / f"{card.ref}.json")
    except OSError:
        log.exception("%s: saving the review report failed", card.ref)


def _recovered(ref: str) -> tuple[str, float]:
    """The longest text the board still has of a finished ticket's result, and when it finished."""
    det = localboard.details(ref)
    best, at = "", 0.0
    for e in det["log"]:
        line = e["line"]
        for prefix in ("• said: ", "Jarvis Done: "):
            if line.startswith(prefix):
                if prefix == "Jarvis Done: ":
                    at = e["at"]
                if len(line) - len(prefix) > len(best):
                    best = line[len(prefix):]
    t = localboard.get(ref)
    if t and len(t.note) > len(best):
        best = t.note
    return best, at


def _load(ref: str) -> dict | None:
    try:
        return json.loads((DIR / f"{ref}.json").read_text())
    except (OSError, ValueError):
        return None


def _entry(ref: str, meta: dict, with_report: bool) -> dict | None:
    d = _load(ref)
    if d is None:
        t = localboard.get(ref)
        if not t or t.status != "Done":
            return None
        report, at = _recovered(ref)
        if not report:
            return None
        d = _summary(ref, t.project, t.title, meta.get("kind", "review"), meta.get("of", ""), at, report, len(report) >= CUT)
        d["report"] = report
    if not with_report:
        d.pop("report", None)
    return d


def history() -> list[dict]:
    """Every finished automatic review of the Code Reviewer, newest first, without the report texts."""
    rows = [e for ref, meta in autoreview._load()["tickets"].items()
            if meta.get("kind") in ("review", "check") and (e := _entry(ref, meta, False))]
    return sorted(rows, key=lambda r: r["at"], reverse=True)


def one(ref: str) -> dict | None:
    meta = autoreview._load()["tickets"].get(ref.strip().lower())
    return _entry(ref.strip().lower(), meta, True) if meta and meta.get("kind") in ("review", "check") else None
