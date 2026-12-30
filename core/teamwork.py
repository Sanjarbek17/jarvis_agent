"""Several employees on one piece of work, without clashing (ticket 76a71d75).

Same shape as the builder-critic loop (core/bcloop.py: files on disk, one ticket per role, `after` chains them), but
for a team that works in PARALLEL on separate parts and is joined at the end. The Tester stays the loop's Critic:
the integrator's finished result goes to a Tester ticket, which can reject it and send it back.

State of a team lives in <var>/teams/<slug>/ (one place every worker of the project can read, whatever its git
worktree): the workers share it, the git repo only gets the code.

    team.json     slug, project, repo, base branch, goal, integrator, members {employee: {part, branch}}
    plan.md       THE one written shared plan (parts, interfaces, who does what); the lead or the builder writes it
    owners.json   file ownership {path: employee}; a path is a file or a folder prefix; claims may not overlap
    decisions.md  every shared decision, one line each, in one place (append only)
    inbox/<e>.md  direct messages between employees, only when something blocks; read and cleared by the receiver

Rules: change only files you own; need another's file => message the employee who owns it (never Sanjar),
never edit it; work outside your part => a `HANDOFF:` line to the lead, who assigns it. One employee, the
integrator, merges every member's branch into `join-<slug>`, refuses a branch that touched files it doesn't own,
checks that no member's change was lost, then runs the whole thing's tests.
"""
import json
import re
import subprocess
import time
from pathlib import Path

from . import employees, localboard
from .paths import VAR

ROOT = VAR / "teams"


def slug_of(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:40].strip("-") or "team"


def dir_of(slug: str) -> Path:
    return ROOT / slug_of(slug)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=120)


def load(slug: str) -> dict:
    try:
        return json.loads((dir_of(slug) / "team.json").read_text())
    except (OSError, ValueError):
        raise ValueError(f"no team {slug!r}")


def _save(team: dict) -> None:
    d = dir_of(team["slug"])
    d.mkdir(parents=True, exist_ok=True)
    (d / "team.json").write_text(json.dumps(team, indent=1))


def create(slug: str, project: str, repo: str, goal: str, members: dict[str, str], integrator: str = "",
           base: str = "dev") -> dict:
    """members: {employee id: the part it does}. integrator: one of them (default the first), who joins and tests."""
    slug = slug_of(slug)
    if dir_of(slug).exists():
        raise ValueError(f"team {slug} already exists")
    members = {employees.resolve(e): part for e, part in members.items()}
    if len(members) < 2:
        raise ValueError("a team needs at least two employees (a small fix goes to one employee alone)")
    integrator = employees.resolve(integrator) if integrator else next(iter(members))
    if integrator not in members:
        raise ValueError("the integrator must be a member of the team")
    team = {"slug": slug, "project": project, "repo": str(repo), "base": base, "goal": goal, "integrator": integrator,
            "members": {e: {"part": p, "branch": f"team-{slug}/{e}"} for e, p in members.items()},
            "created": time.time()}
    _save(team)
    d = dir_of(slug)
    (d / "owners.json").write_text("{}")
    (d / "decisions.md").write_text("")
    (d / "plan.md").write_text(f"# Plan: {goal}\n\n(Not written yet: the lead or the integrator fills this in first.)\n")
    (d / "inbox").mkdir()
    return team


def write_plan(slug: str, text: str) -> None:
    load(slug)
    (dir_of(slug) / "plan.md").write_text(text.rstrip() + "\n")


def plan(slug: str) -> str:
    return (dir_of(slug) / "plan.md").read_text()


# ---- file ownership -----------------------------------------------------------------------------------------------

def _norm_path(p: str) -> str:
    return str(Path(p.strip().lstrip("/")).as_posix()).rstrip("/").removeprefix("./")


def owners(slug: str) -> dict[str, str]:
    return json.loads((dir_of(slug) / "owners.json").read_text())


def _overlap(a: str, b: str) -> bool:
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def claim(slug: str, emp: str, path: str) -> str:
    """Take a file or folder as yours. ValueError if it overlaps what another employee already owns."""
    team = load(slug)
    emp = employees.resolve(emp)
    if emp not in team["members"]:
        raise ValueError(f"{emp} is not in team {slug}")
    path = _norm_path(path)
    if not path or path.startswith(".."):
        raise ValueError("a path inside the repo, please")
    own = owners(slug)
    for other, who in own.items():
        if who != emp and _overlap(path, other):
            raise ValueError(f"{path} overlaps {other}, owned by {who}: message them instead of taking it")
    own[path] = emp
    (dir_of(slug) / "owners.json").write_text(json.dumps(own, indent=1, sort_keys=True))
    return path


def owner_of(slug: str, path: str) -> str:
    path = _norm_path(path)
    for p, who in owners(slug).items():
        if path == p or path.startswith(p + "/"):
            return who
    return ""


def violations(slug: str, emp: str, changed: list[str]) -> list[str]:
    """The changed paths that are not this employee's (unowned files count: claim them first)."""
    emp = employees.resolve(emp)
    return [c for c in changed if owner_of(slug, c) != emp]


# ---- decisions and messages ---------------------------------------------------------------------------------------

def decide(slug: str, emp: str, text: str) -> None:
    load(slug)
    line = " ".join(text.split())
    if not line:
        raise ValueError("empty decision")
    with (dir_of(slug) / "decisions.md").open("a") as f:
        f.write(f"- ({time.strftime('%Y-%m-%d %H:%M')}, {employees.resolve(emp) or 'lead'}) {line}\n")


def decisions(slug: str) -> str:
    return (dir_of(slug) / "decisions.md").read_text()


def message(slug: str, sender: str, to: str, text: str) -> None:
    team = load(slug)
    to = employees.resolve(to)
    if to not in team["members"]:
        raise ValueError(f"{to} is not in team {slug}")
    with (dir_of(slug) / "inbox" / f"{to}.md").open("a") as f:
        f.write(f"- from {employees.resolve(sender) or 'lead'} ({time.strftime('%H:%M')}): {' '.join(text.split())}\n")


def inbox(slug: str, emp: str, clear: bool = True) -> str:
    path = dir_of(slug) / "inbox" / f"{employees.resolve(emp)}.md"
    text = path.read_text() if path.exists() else ""
    if clear and text:
        path.write_text("")
    return text


# ---- joining ------------------------------------------------------------------------------------------------------

def changed_files(repo: Path, base: str, branch: str) -> list[str]:
    r = _git(repo, "diff", "--name-only", f"{base}...{branch}")
    if r.returncode:
        raise ValueError(f"git diff {base}...{branch} failed: {r.stderr.strip()}")
    return [l for l in r.stdout.splitlines() if l]


def join(slug: str) -> dict:
    """The integrator's step: merge every member's branch into `join-<slug>` (made from the base branch).
    Refuses a member that changed files it doesn't own, and checks afterwards that every file a member changed is
    exactly as that member left it (nothing overwritten). Returns {ok, branch, problems, merged}; on a problem
    nothing half-merged is left (the integration branch is dropped)."""
    team = load(slug)
    repo, base, out = Path(team["repo"]), team["base"], f"join-{team['slug']}"
    problems, merged = [], []
    for emp, m in team["members"].items():
        if _git(repo, "rev-parse", "--verify", "-q", m["branch"]).returncode:
            problems.append(f"{emp}: branch {m['branch']} doesn't exist yet")
            continue
        bad = violations(slug, emp, changed_files(repo, base, m["branch"]))
        if bad:
            problems.append(f"{emp} changed files that are not theirs: {', '.join(bad)}")
    if problems:
        return {"ok": False, "branch": out, "problems": problems, "merged": merged}
    if _git(repo, "checkout", "-B", out, base).returncode:
        return {"ok": False, "branch": out, "problems": [f"can't make branch {out} from {base}"], "merged": merged}
    for emp, m in team["members"].items():
        r = _git(repo, "merge", "--no-ff", "-m", f"team {slug}: join {emp}'s part", m["branch"])
        if r.returncode:
            _git(repo, "merge", "--abort")
            problems.append(f"merging {emp}'s part failed: {(r.stdout + r.stderr).strip()[:300]}")
            break
        merged.append(emp)
    if not problems:                                  # nothing lost: each changed file ends as its owner wrote it
        for emp, m in team["members"].items():
            for f in changed_files(repo, base, m["branch"]):
                a, b = _git(repo, "rev-parse", f"{out}:{f}"), _git(repo, "rev-parse", f"{m['branch']}:{f}")
                if a.stdout.strip() != b.stdout.strip():
                    problems.append(f"{f}: {emp}'s version was overwritten in the join")
    if problems:
        _git(repo, "checkout", "-q", base)
        _git(repo, "branch", "-D", out)
        return {"ok": False, "branch": out, "problems": problems, "merged": []}
    return {"ok": True, "branch": out, "problems": [], "merged": merged}


# ---- tickets and prompts ------------------------------------------------------------------------------------------

def _cli() -> str:
    from .config import HERE
    return f"{HERE / '.venv/bin/python'} {HERE / 'scripts/team.py'}"


def team_note(team: dict, emp: str) -> str:
    """The team section of an employee's ticket text."""
    cli, slug = _cli(), team["slug"]
    me = team["members"][emp]
    join_part = (f"\nYou are the INTEGRATOR: after all parts are done (this ticket starts then) run `{cli} join {slug}`, fix "
                 f"nothing in others' files (send it back with `{cli} message`), run the whole project's tests on branch "
                 f"`join-{slug}`, then merge that branch into `dev`.\n" if emp == team["integrator"] else "")
    return f"""
TEAM WORK `{slug}`: {team['goal']}
You are {emp}; your part: {me['part']}. Work on git branch `{me['branch']}` (made from `{team['base']}`).
Repo: {team['repo']}. Everything shared lives in `{dir_of(slug)}` (never in the repo):
1. Read the plan: `{cli} plan {slug}`; decisions: `{cli} decisions {slug}`; your messages: `{cli} inbox {slug} {emp}`.
2. Claim the files/folders you will change BEFORE editing: `{cli} claim {slug} {emp} <path>` (refused if someone owns it).
3. Change only files you own. Need a change in someone else's file or an interface: `{cli} message {slug} {emp} <to> "<what>"`; message only when something blocks you.
4. Record shared choices once: `{cli} decide {slug} {emp} "<decision>"`.
5. Before finishing: `{cli} check {slug} {emp}` must say OK.
{join_part}"""


def _file_ticket(project: str, title: str, body: str, *, queued: bool, employee: str, after: str, host: str = "") -> str:
    """File one ticket on the MAIN board and return its ref (ticket eeee1452).

    Root cause it fixes: launch wrote straight into this node's boards.db. On a server that isn't running Jarvis
    that file is a private copy no runner reads, so the whole team's tickets were stranded. Same route as
    scripts/board.py: when another node runs Jarvis, the add goes to its node agent (/relay/board)."""
    from . import relay
    url = relay.target_retrying()
    if not url:
        return localboard.add_ticket(project, title, body, queued=queued, employee=employee, after=after, host=host).ref
    argv = ["add", project, title[:200], "--text-file", "-", "--employee", employee]
    argv += (["--queue"] if queued else []) + (["--after", after] if after else []) + (["--host", host] if host else [])
    res = relay.post(url, "/relay/board", {"argv": argv, "stdin": body}, timeout=60)
    ref = (res.get("out") or "").strip()
    if res.get("rc") != 0 or not re.fullmatch(r"[0-9a-f]{8}", ref):
        raise ValueError(f"couldn't file the ticket on the main board: {res.get('err') or res.get('error') or res}")
    return ref


def launch(slug: str, project: str, repo: str, goal: str, parts: dict[str, str], plan_text: str,
           integrator: str = "", base: str = "dev", queued: bool = True, tester: str = "") -> dict:
    """The lead starts a team: creates it, writes the plan, files one ticket per employee (assigned to them) on the
    main board. Order: the parts run in PARALLEL (no `after`), the integrator waits for all parts and joins, the
    tester (if any) waits for the integrator and checks the joined result.

    The shared state (plan, decisions, messages, branches) lives in var/teams and the repo of THIS node, so when
    the team is launched from a server, every ticket is pinned to that server (`host`) to see them."""
    from . import relay
    tester = employees.resolve(tester) if tester else ""
    if tester and (tester not in {employees.resolve(e) for e in parts}
                   or tester == (employees.resolve(integrator) if integrator else employees.resolve(next(iter(parts))))):
        raise ValueError("the tester must be a team member other than the integrator")
    team = create(slug, project, repo, goal, parts, integrator, base)
    write_plan(team["slug"], plan_text)
    integ, host = team["integrator"], ""
    if relay.target_retrying():
        host = relay.node_name()
    team["tester"], team["host"] = tester, host

    def file(emp: str, title: str, after: str) -> str:
        return _file_ticket(project, title[:200], f"{team['members'][emp]['part']}\n{team_note(team, emp)}",
                            queued=queued, employee=emp, after=after, host=host)

    refs: dict[str, str] = {}
    for emp, m in team["members"].items():
        if emp not in (integ, tester):
            refs[emp] = file(emp, f"[Team {team['slug']}] {emp}: {m['part']}", "")
    refs[integ] = file(integ, f"[Team {team['slug']}] {integ}: {team['members'][integ]['part']} and join all parts",
                       ",".join(refs.values()))
    if tester:
        refs[tester] = file(tester, f"[Team {team['slug']}] {tester}: {team['members'][tester]['part']}", refs[integ])
    team["tickets"] = refs
    _save(team)
    return team
