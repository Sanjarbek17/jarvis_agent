"""The story of one piece of work for the website (ticket c66eff13): the tickets that follow each other
(design, then build, then test...), what each produced and what Sanjar decided along the way.

Only what is recorded is shown, nothing is made up:
- the link between tickets is the `prev` column (a follow-up filed from a finished ticket) or `after` (a ticket
  that waits for another one); a ticket with neither and nobody pointing at it has no story;
- the result is the ticket's own "Jarvis Done: ..." log line, the pictures are the PNG/JPG files in var/shots/<ref>/;
- decisions are Sanjar's own notes on the ticket ("Sanjar added" / "Sanjar answered" entries in its text or log).
"""
import re
import time
from datetime import datetime, timezone

from . import localboard
from .config import SHOTS

PIC = re.compile(r"^[\w][\w .\-]*\.(png|jpe?g|webp|gif)$", re.I)
NOTE = re.compile(r"^Sanjar (added|answered)\b[^:]*:\s*(.*)$", re.S)
DONE_LINE = "Jarvis Done: "
MAX_STEPS = 12


def _rows(con, where: str = "", args: tuple = ()) -> list[dict]:
    return [dict(r) for r in con.execute(f"SELECT * FROM tickets {where}", args)]


def _links(row: dict) -> set[str]:
    """The refs this ticket continues from."""
    out = {x.strip().lower() for x in (row.get("prev") or "").split(",") if x.strip()}
    out |= {x.strip().lower() for x in (row.get("after") or "").split(",") if x.strip()}
    out.discard(row["ref"])
    return out


def chain(ref: str) -> list[dict]:
    """Every ticket linked with `ref`, in order (by link, then by creation). [] when it stands alone."""
    ref = ref.strip().lower()
    with localboard._db() as con:
        rows = {r["ref"]: r for r in _rows(con, "WHERE prev != '' OR after != ''")}
        me = con.execute("SELECT * FROM tickets WHERE ref = ?", (ref,)).fetchone()
        if not me:
            return []
        rows.setdefault(ref, dict(me))
        # parents may carry no link of their own: load them by ref
        todo, seen = [ref], set()
        while todo:
            cur = todo.pop()
            if cur in seen or len(seen) > 60:
                continue
            seen.add(cur)
            row = rows.get(cur)
            if row is None:
                got = con.execute("SELECT * FROM tickets WHERE ref = ?", (cur,)).fetchone()
                if not got:
                    continue
                row = rows[cur] = dict(got)
            for p in _links(row):
                todo.append(p)
            todo.extend(r["ref"] for r in rows.values() if cur in _links(r))
    group = [rows[r] for r in seen if r in rows]
    if len(group) < 2:
        return []
    depth: dict[str, int] = {}

    def level(r: dict, guard: int = 0) -> int:
        if r["ref"] in depth:
            return depth[r["ref"]]
        ups = [rows[p] for p in _links(r) if p in rows and guard < 30]
        depth[r["ref"]] = 0 if not ups else 1 + max(level(u, guard + 1) for u in ups)
        return depth[r["ref"]]

    for r in group:
        level(r)
    group.sort(key=lambda r: (depth[r["ref"]], r["created"], r["ref"]))
    return group[:MAX_STEPS]


def pictures(ref: str) -> list[str]:
    d = SHOTS / ref
    try:
        names = sorted(p.name for p in d.iterdir() if p.is_file() and PIC.match(p.name))
    except OSError:
        return []
    return names[:60]


def pic_label(name: str) -> str:
    stem = re.sub(r"\.\w+$", "", name)
    stem = re.sub(r"^(OLD-replaced-)?(desktop|phone|desk|mobile)?[-_]*[a-z]?\d*[-_]+", "", stem, count=1, flags=re.I) or stem
    return stem.replace("-", " ").replace("_", " ")[:28]


def decisions_of(body: str, log: list[dict]) -> list[dict]:
    """Sanjar's own notes on the ticket. The body keeps them as paragraphs starting "Sanjar added (...):"."""
    out = []
    for para in re.split(r"\n\s*\n", body or ""):
        m = NOTE.match(para.strip())
        if m and m.group(2).strip():
            out.append({"at": 0, "who": "Sanjar", "text": _short(m.group(2)), "kind": m.group(1)})
    for l in log:
        m = NOTE.match(l["line"].strip())
        if m and m.group(2).strip():
            out.append({"at": l["at"], "who": "Sanjar", "text": _short(m.group(2)), "kind": m.group(1)})
    return out[:8]


def _short(text: str, n: int = 280) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def _iso(ts: str) -> float:
    try:
        d = datetime.fromisoformat(ts)
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def step_of(row: dict, log: list[dict]) -> dict:
    started = log[0]["at"] if log else _iso(row["created"])
    done_at, summary = 0.0, ""
    for l in log:
        if l["line"].startswith(DONE_LINE):
            done_at, summary = l["at"], l["line"][len(DONE_LINE):]
    if not done_at and row["jarvis"] == "Done":
        marked = [l for l in log if l["line"].startswith("Marked Done")]
        done_at = marked[-1]["at"] if marked else _iso(row["edited"])
    summary = re.sub(r"\n\s*\n+", "\n", summary).strip()
    return {"ref": row["ref"], "project": row["project"], "title": row["title"], "employee": row["employee"],
            "jarvis": row["jarvis"], "status": row["status"], "started": started if log else 0,
            "finished": done_at if row["jarvis"] == "Done" else 0,
            "summary": _short(summary, 700), "pictures": [{"name": n, "label": pic_label(n)} for n in pictures(row["ref"])],
            "decisions": decisions_of(row["body"], log), "after": sorted(_links(row))}


def story(ref: str) -> dict | None:
    """{ref, steps: [...], waits} for the piece of work this ticket belongs to; None when it stands alone."""
    group = chain(ref)
    if not group:
        return None
    steps = []
    with localboard._db() as con:
        for row in group:
            log = [dict(r) for r in con.execute("SELECT at, line FROM log WHERE ref = ? ORDER BY id", (row["ref"],))]
            steps.append(step_of(row, log))
    by = {s["ref"]: s for s in steps}
    for s in steps:
        waiting = [by[p]["ref"] for p in s["after"] if p in by and by[p]["jarvis"] != "Done"]
        s["waits_for"] = waiting[0] if waiting else ""
    return {"ref": ref.strip().lower(), "steps": steps, "at": time.time()}


def history(emp: str, limit: int = 25) -> list[dict]:
    """The employee's latest tickets, newest first, from every local board."""
    with localboard._db() as con:
        rows = con.execute("SELECT ref, project, title, jarvis, status, edited FROM tickets WHERE employee = ? "
                           "ORDER BY edited DESC LIMIT ?", (emp, limit)).fetchall()
    return [dict(r) for r in rows]

