"""Generic Builder-Critic loop for ANY project (ticket 066f94ac).

Generalizes core/storyloop.py: one Builder worker ticket and one Critic worker ticket alternate
on the project board. Each is a separate worker run with fresh context, so the Critic never
grades its own work. The Critic must actually run / play / test the result (per the loop's
`test_plan`) and write concrete feedback; the Builder then fixes it. Rounds repeat between
min_rounds and max_rounds until the Critic's scores clear the pass bar.

State lives in the project repo (`.jarvis/bc-loops/<slug>.json`), reviews in
`.jarvis/bc-loops/<slug>/round-XX.md`, so several loops (different slugs) can coexist.
Reuses storyloop's git / board-ticket helpers; only the prompts, rubric and state are generic.
"""
import base64
import json
import os
import re
import time
from pathlib import Path

from . import folderlinks, localboard, relay, storyloop
from .config import DEV, HERE, NODE_NAME, PROJECTS, STATE, reload_projects

LOOPS_DIR_REL = Path(".jarvis/bc-loops")
DEFAULT_DIMENSIONS = ("functionality", "quality_polish", "goal_fit", "robustness", "wow_factor")
HARD_MAX_ROUNDS = 10
DEFAULT_MAX_ROUNDS = 5
DEFAULT_MIN_ROUNDS = 2
DEFAULT_MIN_SCORE = 8.0
DEFAULT_MIN_AVERAGE = 8.5
RUNTIME_FILE = STATE / "bc_loop_runtime.json"
TITLE_PREFIX = "[BC Loop"
VERDICTS = ("REVISE", "PASS")

_git = storyloop._git
verify_clean_and_pushed = storyloop.verify_clean_and_pushed
commit_and_push_dev = storyloop.commit_and_push_dev


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:40].strip("-") or "loop"


def default_repo(project: str) -> Path:
    reload_projects()
    folderlinks.ensure()   # a folder kept outside ~/dev gets its link (ticket cefc5569)
    folders = PROJECTS.get(project, {}).get("folders") or []
    if not folders:
        raise ValueError(f"project {project!r} has no folders in config/projects.json")
    return (DEV / folders[0]).resolve()


def loop_host(project: str, host: str = "") -> str:
    """Machine the loop's tickets (and its repo) live on: the explicit host, else the project's own."""
    return (host or "").strip().lower() or str(PROJECTS.get(project, {}).get("host") or "").strip().lower()


def is_remote(project: str, repo: Path, host: str = "") -> bool:
    """The loop's repo is on another server. Decided by the project's host, NOT by whether a clone happens to
    exist here (a project can have a stale clone on a machine that isn't its host: ticket ec5f9efd).
    Projects with no host fall back to whether there is a repo on this machine."""
    h = loop_host(project, host)
    if h:
        return h != NODE_NAME
    return not (repo / ".git").exists()


def state_rel(slug: str) -> Path:
    return LOOPS_DIR_REL / f"{slug}.json"


def review_rel(slug: str, round_num: int) -> str:
    return str(LOOPS_DIR_REL / slug / f"round-{round_num:02d}.md")


def _cli() -> str:
    """Command a Builder/Critic runs. The ticket may run on another node than the one queueing it,
    so a path under the home dir is written as $HOME/... (the shell resolves it where the ticket runs;
    every node keeps Jarvis at the same place under its own home)."""
    try:
        base = "$HOME/" + HERE.relative_to(Path.home()).as_posix()
    except ValueError:
        base = str(HERE)
    return f"{base}/.venv/bin/python {base}/scripts/bc_loop.py"


def load_state(repo: Path, slug: str) -> dict:
    path = repo / state_rel(slug)
    if not path.exists():
        raise FileNotFoundError(f"no builder-critic loop {slug!r} in {repo}")
    return json.loads(path.read_text())


def save_state(repo: Path, state: dict) -> Path:
    path = repo / state_rel(state["slug"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    os.replace(tmp, path)
    return path


def list_loops(repo: Path) -> list[str]:
    d = repo / LOOPS_DIR_REL
    return sorted(p.stem for p in d.glob("*.json")) if d.is_dir() else []


def find_slug(repo: Path, slug: str = "") -> str:
    """Resolve an explicit slug, or the only (or only running) loop in the repo."""
    if slug:
        return slug
    slugs = list_loops(repo)
    if not slugs:
        raise FileNotFoundError(f"no builder-critic loop in {repo}")
    if len(slugs) == 1:
        return slugs[0]
    running = [s for s in slugs if load_state(repo, s).get("status") == "running"]
    if len(running) == 1:
        return running[0]
    raise ValueError(f"several loops in {repo} ({', '.join(slugs)}); pass --slug")


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _save_runtime(key: str, ticket_ref: str) -> None:
    try:
        data = json.loads(RUNTIME_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    data[key] = {"active_ticket": ticket_ref, "updated_at": time.time()}
    RUNTIME_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = RUNTIME_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, RUNTIME_FILE)


def tag(state: dict) -> str:
    return f"{TITLE_PREFIX} {state['slug']}"


def _open_loop_ticket(state: dict, ignore_ref: str = "") -> str:
    """Ref of a Queued/Working ticket of THIS loop (matched by title tag), if any."""
    project, t_tag = state["project"], tag(state)
    ignore = (ignore_ref or "").strip().lower()
    if not relay.target():
        for t in localboard.tickets(project):
            if t.ref.lower() != ignore and t.title.startswith(t_tag) and t.jarvis in ("Queued", "Working"):
                return t.ref
        return ""
    out = storyloop._run_board_cli(["list", project])
    for line in out.splitlines():
        ref = line.split(" ", 1)[0].strip().lower()
        if ref and ref != ignore and t_tag in line and ("Jarvis Queued" in line or "Jarvis Working" in line):
            return ref
    return ""


def _add_ticket(state: dict, title: str, body: str, after: str = "", by_sanjar: bool = False) -> str:
    host = state.get("host", "")
    if not relay.target() and not host:
        return storyloop._add_board_ticket(state["project"], title, body, after=after, by_sanjar=by_sanjar)
    argv = ["add", state["project"], title, "--text-file", "-", "--queue"]
    if after.strip():
        argv += ["--after", after.strip().lower()]
    if host:
        argv += ["--host", host]
    if by_sanjar:
        argv += ["--by-sanjar"]
    ref = storyloop._run_board_cli(argv, stdin=body).splitlines()[-1].strip()
    if app_chat := os.environ.get("JARVIS_APP_CHAT", "").strip():
        from . import origin
        origin.set(ref, {"channel": "app", "chat": app_chat})
    return ref


def evaluate_quality(scores: dict, verdict: str, round_num: int, state: dict, critical_issues: int = 0) -> dict:
    """Validate Critic scores; enforce pass bar and min_rounds. PASS is downgraded to REVISE if unmet."""
    norm = (verdict or "").strip().upper()
    if norm not in VERDICTS:
        raise ValueError(f"verdict must be one of {VERDICTS}, got {verdict!r}")
    if critical_issues < 0:
        raise ValueError("critical_issues cannot be negative")
    qb = state["quality_bar"]
    dims = qb["dimensions"]
    cleaned: dict[str, float] = {}
    for dim in dims:
        if dim not in scores:
            raise ValueError(f"missing score dimension {dim!r} (needed: {', '.join(dims)})")
        val = float(scores[dim])
        if not (1.0 <= val <= 10.0):
            raise ValueError(f"score for {dim!r} must be between 1 and 10, got {val}")
        cleaned[dim] = round(val, 2)
    avg = round(sum(cleaned.values()) / len(dims), 2)
    low = min(cleaned.values())
    failures = []
    if round_num < state["min_rounds"]:
        failures.append(f"round {round_num} < min_rounds {state['min_rounds']}")
    if low < qb["min_dimension_score"]:
        failures.append(f"lowest dimension {low} < {qb['min_dimension_score']}")
    if avg < qb["min_average_score"]:
        failures.append(f"average {avg} < {qb['min_average_score']}")
    if critical_issues > qb["max_critical_issues"]:
        failures.append(f"critical_issues {critical_issues} > {qb['max_critical_issues']}")
    passed = norm == "PASS" and not failures
    if passed:
        reason = "quality bar met"
    elif norm == "PASS":
        reason = "downgraded to REVISE (" + "; ".join(failures) + ")"
    else:
        reason = "critic requested revisions"
    return {
        "requested_verdict": norm, "effective_verdict": "PASS" if passed else "REVISE",
        "passed": passed, "average": avg, "min_score": low, "scores": cleaned,
        "critical_issues": critical_issues, "reason": reason,
    }


def _context_block(state: dict) -> str:
    lines = [f"Project: {state['project']}", f"Overall goal: {state['goal']}"]
    if state.get("test_plan"):
        lines.append(f"How the result must be tested / played: {state['test_plan']}")
    if state.get("focus"):
        lines.append(f"Focus: {state['focus']}")
    return "\n".join(lines)


def encode_state(state: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(state).encode()).decode()


def init_state(repo: Path, blob: str) -> dict:
    """Create the loop state inside the repo where the Builder runs (loops for projects on another server)."""
    state = json.loads(base64.urlsafe_b64decode(blob.encode()))
    if (repo / state_rel(state["slug"])).exists():
        return {"ok": True, "slug": state["slug"], "created": False}
    save_state(repo, state)
    sha = commit_and_push_dev(repo, f"bc-loop {state['slug']}: start round 1", [str(state_rel(state["slug"]))])
    return {"ok": True, "slug": state["slug"], "created": True, "commit": sha}


def build_builder_prompt(state: dict) -> str:
    r, max_r, slug = state["round"], state["max_rounds"], state["slug"]
    init = ""
    if state.get("remote_init"):
        blob = encode_state({k: v for k, v in state.items() if k != "remote_init"})
        init = ("0. This loop was started from another machine, so its state file doesn't exist in this repo yet. FIRST run "
                "(on the `dev` branch, clean tree; it commits and pushes the state file):\n   ```\n"
                f"   {_cli()} init --repo . --slug {slug} --state {blob}\n   ```\n"
                "   then continue on your own branch from `dev`.\n")
    prev = review_rel(slug, r - 1) if r > 1 else ""
    read = (f"**Read first:** `{prev}`, the Critic's concrete findings. Fix EVERY issue at its root cause "
            "(no workarounds), and re-check each one yourself.\n" if prev
            else "This is round 1: build the first version of the goal (read the repo and its CLAUDE.md/AGENTS.md first).\n")
    return f"""You are the **Builder** in a Builder-Critic loop `{slug}` (round {r}/{max_r}).
A separate Critic worker (fresh context, never sees your thoughts) will test your result next; do not review yourself in its place.

{_context_block(state)}

{read}
{init}1. Work on your own branch, build/fix the result, run the project's own tests and try it yourself.
2. Do NOT write or edit anything under `{LOOPS_DIR_REL}/` except through the command below (reviews belong to the Critic).
3. Record your step:
   ```
   {_cli()} record-builder --repo . --slug {slug} --summary "<1-line: what you built/fixed and how to run/test it>"
   ```
4. Commit, merge your branch into `dev`, `git push origin dev` (git status must be clean and pushed).
5. Queue the Critic. `record-builder` alone does NOT create it; without this command the loop stalls:
   ```
   {_cli()} queue-next --repo . --slug {slug}
   ```
   (It chains the round {r} Critic after this ticket via `--after "$JARVIS_OWNER"`.)
   Your ticket is not finished until that command printed `"queued": true`.
In your final summary say exactly how the Critic can run/open the result (commands, URL, ports)."""


def build_critic_prompt(state: dict) -> str:
    r, max_r, min_r, slug = state["round"], state["max_rounds"], state["min_rounds"], state["slug"]
    qb = state["quality_bar"]
    rev = review_rel(slug, r)
    prev = review_rel(slug, r - 1) if r > 1 else ""
    dims = qb["dimensions"]
    ex = json.dumps({d: 7 for d in dims})
    prev_line = (f"- Read `{prev}` and verify the Builder really fixed each earlier finding, not just patched symptoms.\n" if prev else "")
    return f"""You are the independent **Critic** in a Builder-Critic loop `{slug}` (round {r}/{max_r}).
You are a separate worker with fresh context. Be demanding, specific and honest; never rubber-stamp.

{_context_block(state)}

1. Read the Builder's last summary (`{_cli()} status --repo . --slug {slug}`) and the code.
{prev_line}2. **Actually run / play / test the result** (build it, start it, click through it, run the tests, use a headless browser
   or two clients for multiplayer, etc. as the test plan says). Reading code alone is NOT a review. Save evidence (logs, screenshots)
   next to the review if useful. Don't edit the product code yourself.
3. Write the review ONLY to `{rev}`: what you ran and saw, then a numbered list of concrete findings
   (severity critical/major/minor, exact steps to reproduce, expected vs actual, suggested fix).
4. Score every dimension 1-10: {', '.join(dims)}. Verdict PASS only if all scores >= {qb['min_dimension_score']}, average >= {qb['min_average_score']},
   critical issues <= {qb['max_critical_issues']} and round >= {min_r}; otherwise REVISE (the command downgrades a too-generous PASS).
5. Record it:
   ```
   {_cli()} record-critic --repo . --slug {slug} --verdict REVISE --scores '{ex}' --critical-issues 0 --review-file {rev} --summary "<1-line verdict and top finding>"
   ```
6. Commit `{rev}` and `{state_rel(slug)}`, merge into `dev`, `git push origin dev` (clean and pushed).
7. Advance the loop: `{_cli()} queue-next --repo . --slug {slug}`
   (REVISE and round < {max_r}: queues the round {r + 1} Builder; PASS or max rounds: finishes the loop.)
In your final summary state the verdict and scores."""


def start_loop(
    repo: Path | None = None, *, project: str, goal: str, slug: str = "", test_plan: str = "",
    focus: str = "", host: str = "", max_rounds: int = DEFAULT_MAX_ROUNDS, min_rounds: int = DEFAULT_MIN_ROUNDS,
    dimensions: list[str] | None = None, min_score: float = DEFAULT_MIN_SCORE, min_average: float = DEFAULT_MIN_AVERAGE,
    max_critical: int = 0, commit_and_push: bool = True, by_sanjar: bool = False,
) -> dict:
    repo = (repo or default_repo(project)).resolve()
    # The project may live on another server: then this machine has no copy of the repo, and the Builder
    # ticket (which runs on the project's host) creates the state file there instead (ticket ee36d6c8).
    remote = is_remote(project, repo, host)
    if remote and not loop_host(project, host):
        raise ValueError(f"{repo} is not a git repository and project {project!r} has no host")
    if not remote and not (repo / ".git").exists():
        raise ValueError(f"{repo} is not a git repository")
    if not (goal or "").strip():
        raise ValueError("goal is required")
    if not (1 <= max_rounds <= HARD_MAX_ROUNDS):
        raise ValueError(f"max_rounds must be between 1 and {HARD_MAX_ROUNDS}, got {max_rounds}")
    if not (1 <= min_rounds <= max_rounds):
        raise ValueError(f"min_rounds must be between 1 and max_rounds ({max_rounds}), got {min_rounds}")
    dims = [slugify(d).replace("-", "_") for d in (dimensions or DEFAULT_DIMENSIONS)]
    if not dims or len(set(dims)) != len(dims):
        raise ValueError("dimensions must be a non-empty list of distinct names")
    slug = slugify(slug or goal)
    state = {
        "slug": slug, "project": project, "goal": goal.strip(), "test_plan": test_plan.strip(), "focus": focus.strip(),
        "host": loop_host(project, host) if remote else host.strip(), "started_at": int(time.time()), "status": "running", "round": 1, "phase": "builder",
        "max_rounds": max_rounds, "min_rounds": min_rounds,
        "quality_bar": {"min_dimension_score": min_score, "min_average_score": min_average,
                        "max_critical_issues": max_critical, "dimensions": dims},
        "last_verdict": "", "last_scores": {}, "history": [],
    }
    if active := _open_loop_ticket(state):
        raise RuntimeError(f"loop {slug!r} already has an active ticket ({active}) on {project}")
    if (repo / state_rel(slug)).exists() and load_state(repo, slug).get("status") == "running":
        raise RuntimeError(f"loop {slug!r} is already running on {project}; stop it first")
    sha = ""
    if remote:
        state["remote_init"] = True
    else:
        save_state(repo, state)
        sha = commit_and_push_dev(repo, f"bc-loop {slug}: start round 1", [str(state_rel(slug))]) if commit_and_push else ""
    title = f"{tag(state)} R1/{max_rounds}] Builder: {state['goal'][:60]}"
    ref = _add_ticket(state, title, build_builder_prompt(state), by_sanjar=by_sanjar)
    _save_runtime(f"{project}:{slug}", ref)
    return {"ok": True, "slug": slug, "ticket_ref": ref, "round": 1, "max_rounds": max_rounds, "commit": sha, "remote": remote}


def _stop_title(state: dict, at: int) -> str:
    return f"{tag(state)} STOPPED {at}"


def stop_marker_at(state: dict) -> int:
    """Time of a stop request made from the machine running Jarvis for this loop since it started, else 0.
    A loop whose repo is on another server can't have its state file edited from here, so stop leaves a marker
    ticket on the board; the workers there read it (they can reach the board, ticket ec5f9efd)."""
    t_tag = f"{tag(state)} STOPPED "
    started = int(state.get("started_at") or 0)
    best = 0
    try:
        out = storyloop._run_board_cli(["list", state["project"], "--all"])
    except Exception:
        return 0
    for line in out.splitlines():
        if t_tag in line:
            m = re.search(re.escape(t_tag) + r"(\d+)", line)
            if m and int(m.group(1)) >= started:
                best = max(best, int(m.group(1)))
    return best


def _refuse_if_stopped(state: dict) -> None:
    if stop_marker_at(state):
        raise RuntimeError(f"loop {state['slug']!r} was stopped by the user; do not continue or queue anything")


def mark_stopped(project: str, slug: str, host: str = "") -> str:
    """Stop a loop whose repo is on another server: leave the marker ticket (done, never queued)."""
    state = {"project": project, "slug": slug}
    at = int(time.time())
    argv = ["add", project, _stop_title(state, at), "--text", "Stop marker for a Builder-Critic loop. Workers refuse to continue it."]
    if h := loop_host(project, host):
        argv += ["--host", h]
    ref = storyloop._run_board_cli(argv).splitlines()[-1].strip()
    try:
        storyloop._run_board_cli(["edit", ref, "--status", "Done"])
    except Exception:
        pass
    return ref


def record_builder(repo: Path, summary: str, *, slug: str = "", commit_sha: str = "") -> dict:
    repo = repo.resolve()
    state = load_state(repo, find_slug(repo, slug))
    _refuse_if_stopped(state)
    if state["status"] != "running" or state["phase"] != "builder":
        raise RuntimeError(f"cannot record-builder when status={state['status']!r}, phase={state['phase']!r}")
    if not (summary or "").strip():
        raise ValueError("summary is required")
    state["history"].append({
        "round": state["round"], "role": "builder", "ticket_ref": os.environ.get("JARVIS_OWNER", ""),
        "commit": commit_sha or _git(repo, "rev-parse", "--short", "HEAD").stdout.strip(),
        "summary": summary.strip(), "finished_at": _now(),
    })
    state["phase"] = "critic"
    save_state(repo, state)
    return {"ok": True, "round": state["round"], "next_phase": "critic"}


def record_critic(
    repo: Path, *, verdict: str, scores: dict, review_file: str, summary: str,
    slug: str = "", critical_issues: int = 0, commit_sha: str = "",
) -> dict:
    repo = repo.resolve()
    state = load_state(repo, find_slug(repo, slug))
    _refuse_if_stopped(state)
    if state["status"] != "running" or state["phase"] != "critic":
        raise RuntimeError(f"cannot record-critic when status={state['status']!r}, phase={state['phase']!r}")
    rev = (repo / review_file).resolve()
    if repo not in rev.parents or not rev.exists() or not rev.read_text().strip():
        raise ValueError(f"review file missing or empty: {review_file}")
    r = state["round"]
    ev = evaluate_quality(scores, verdict, r, state, critical_issues)
    state["history"].append({
        "round": r, "role": "critic", "ticket_ref": os.environ.get("JARVIS_OWNER", ""),
        "commit": commit_sha or _git(repo, "rev-parse", "--short", "HEAD").stdout.strip(),
        "review_file": review_file, "scores": ev["scores"], "average": ev["average"],
        "critical_issues": critical_issues, "requested_verdict": ev["requested_verdict"],
        "verdict": ev["effective_verdict"], "reason": ev["reason"], "summary": summary.strip(), "finished_at": _now(),
    })
    state["last_verdict"], state["last_scores"] = ev["effective_verdict"], ev["scores"]
    if ev["passed"]:
        state["status"], state["phase"] = "passed", "done"
    elif r >= state["max_rounds"]:
        state["status"], state["phase"] = "max_rounds", "done"
    else:
        state["round"], state["phase"] = r + 1, "builder"
    save_state(repo, state)
    return {"ok": True, "round": r, "status": state["status"], "next_phase": state["phase"],
            "next_round": state["round"], "evaluation": ev}


def release_on_end_ticket(state: dict) -> str:
    """A loop may name a follow-up ticket in state["on_end_ticket"] (e.g. "build the first version after the debate"):
    it is queued with a far-future start time, and when the loop ends (passed or max rounds) this clears that time so
    it can start. `--after` can't do it: it waits for one ticket, not a whole loop. Safe to repeat. Returns the ref."""
    ref = str(state.get("on_end_ticket") or "").strip().lower()
    if not ref:
        return ""
    storyloop._run_board_cli(["edit", ref, "--start-after", ""])
    return ref


def queue_next(repo: Path, *, slug: str = "", after_ref: str = "", skip_git_check: bool = False) -> dict:
    repo = repo.resolve()
    state = load_state(repo, find_slug(repo, slug))
    if stop_marker_at(state):
        return {"ok": True, "queued": False, "status": "stopped", "phase": state["phase"], "reason": "loop was stopped by the user"}
    if state["status"] != "running" or state["phase"] not in ("builder", "critic"):
        out = {"ok": True, "queued": False, "status": state["status"], "phase": state["phase"],
               "reason": f"loop is {state['status']}"}
        if state["status"] in ("passed", "max_rounds"):
            out["released"] = release_on_end_ticket(state)
        return out
    blocker = (after_ref or os.environ.get("JARVIS_OWNER", "")).strip().lower()
    if active := _open_loop_ticket(state, ignore_ref=blocker):
        raise RuntimeError(f"another ticket of loop {state['slug']!r} ({active}) is already open")
    sha = ""
    if not skip_git_check:
        ok, detail = verify_clean_and_pushed(repo)
        if not ok:
            raise RuntimeError(detail)
        sha = detail
    r, max_r, phase = state["round"], state["max_rounds"], state["phase"]
    goal = state["goal"]
    if phase == "critic":
        title, body = f"{tag(state)} R{r}/{max_r}] Critic: test & review {goal[:50]}", build_critic_prompt(state)
    else:
        title, body = f"{tag(state)} R{r}/{max_r}] Builder: fix R{r - 1} findings, {goal[:40]}", build_builder_prompt(state)
    ref = _add_ticket(state, title, body, after=blocker)
    _save_runtime(f"{state['project']}:{state['slug']}", ref)
    return {"ok": True, "queued": True, "ticket_ref": ref, "round": r, "phase": phase, "commit": sha}


def stop_loop(repo: Path | None = None, *, project: str = "", slug: str = "", reason: str = "stopped by user") -> dict:
    repo = (repo or default_repo(project)).resolve()
    state = load_state(repo, find_slug(repo, slug))
    state["status"], state["phase"] = "stopped", "done"
    state["history"].append({"round": state["round"], "role": "system", "summary": reason.strip() or "stopped",
                             "finished_at": _now()})
    save_state(repo, state)
    return {"ok": True, "slug": state["slug"], "status": "stopped", "round": state["round"], "project": state["project"]}


def status_text(repo: Path | None = None, *, project: str = "", slug: str = "") -> str:
    repo = (repo or default_repo(project)).resolve()
    slugs = list_loops(repo)
    if not slugs:
        return f"No builder-critic loop in {repo}."
    if not slug and len(slugs) > 1:
        return "\n\n".join(status_text(repo, slug=s) for s in slugs)
    s = load_state(repo, find_slug(repo, slug))
    lines = [f"Builder-Critic loop {s['slug']} ({s['project']}): status={s['status']}, round={s['round']}/{s['max_rounds']} "
             f"(min {s['min_rounds']}), next={s['phase']}", f"Goal: {s['goal']}"]
    if active := _open_loop_ticket(s):
        lines.append(f"Active ticket: {active}")
    if s["last_verdict"]:
        lines.append(f"Last verdict: {s['last_verdict']} (" + ", ".join(f"{k}={v}" for k, v in s["last_scores"].items()) + ")")
    if s["history"]:
        h = s["history"][-1]
        lines.append(f"Last step: R{h.get('round')} {h.get('role')}: {h.get('summary', '')}")
    return "\n".join(lines)


def status_of(project: str, slug: str) -> str:
    """The loop's status ('running', 'passed', 'max_rounds', 'stopped') read from its state file, or '' when that
    can't be read from this machine (repo on another server, no such loop)."""
    try:
        repo = default_repo(project)
        if is_remote(project, repo):
            return ""
        return load_state(repo, slug).get("status", "")
    except Exception:
        return ""


def repair_stalled(project: str, grace: int = 180) -> list[dict]:
    """A running loop with no open ticket lost its next step (a worker closed its ticket before queue-next, ticket
    745e8253). Queue that step so the loop goes on without Sanjar. grace: seconds the state file must have been
    idle, so a worker that is just about to call queue-next itself is not raced."""
    out = []
    try:
        repo = default_repo(project)
        if is_remote(project, repo):
            return out
        slugs = list_loops(repo)
    except Exception:
        return out
    for slug in slugs:
        try:
            state = load_state(repo, slug)
            if state.get("status") != "running" or state.get("phase") not in ("builder", "critic"):
                continue
            if _open_loop_ticket(state) or stop_marker_at(state):
                continue
            if time.time() - (repo / state_rel(slug)).stat().st_mtime < grace:
                continue
            out.append(queue_next(repo, slug=slug, after_ref=""))
        except Exception as e:
            out.append({"ok": False, "slug": slug, "error": str(e)})
    return out
