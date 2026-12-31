"""Writer-critic story loop controller for Echoes of the Valley (ticket edb39945).

Coordinates alternating Jarvis worker tickets on the project board:
  Writer -> commits & pushes game-design/*.md to dev -> Critic (via --after) ->
  commits & pushes game-design/reviews/round-XX.md to dev -> Writer (next round) -> ...
until the quality bar (EXTRAORDINARY at round >= min_rounds) or max_rounds safeguard is hit.
"""
import json
import os
import subprocess
import time
from pathlib import Path

from . import folderlinks, localboard, origin, relay
from .config import DEV, HERE, PROJECTS, STATE, reload_projects

DEFAULT_PROJECT = "Echoes of the Valley"
DEFAULT_REL_REPO = "game/Echoes of the Valley"
STATE_REL = Path("game-design/story-loop.json")
REVIEWS_DIR_REL = Path("game-design/reviews")
REQUIRED_MD_FILES = (
    "game-design/00-overview.md",
    "game-design/world-and-characters.md",
    "game-design/vocabulary.md",
    "game-design/game-ideas.md",
)
DIMENSIONS = (
    "story_depth",
    "scenario_craft",
    "language_pedagogy",
    "game_ideas",
    "cohesion_consistency",
    "extraordinary_factor",
)
HARD_MAX_ROUNDS = 10
DEFAULT_MAX_ROUNDS = 5
DEFAULT_MIN_ROUNDS = 2
DEFAULT_MIN_SCORE = 9.0
DEFAULT_MIN_AVERAGE = 9.2
RUNTIME_FILE = STATE / "story_loop_runtime.json"
TITLE_PREFIX = "[Story Loop"


def default_repo(project: str = DEFAULT_PROJECT) -> Path:
    reload_projects()
    folderlinks.ensure()   # a folder kept outside ~/dev gets its link (ticket cefc5569)
    folders = PROJECTS.get(project, {}).get("folders") or []
    if folders:
        return (DEV / folders[0]).resolve()
    return (DEV / DEFAULT_REL_REPO).resolve()


def _default_state(project: str = DEFAULT_PROJECT) -> dict:
    return {
        "project": project,
        "status": "idle",
        "round": 0,
        "max_rounds": DEFAULT_MAX_ROUNDS,
        "min_rounds": DEFAULT_MIN_ROUNDS,
        "phase": "writer",
        "focus": "",
        "quality_bar": {
            "min_dimension_score": DEFAULT_MIN_SCORE,
            "min_average_score": DEFAULT_MIN_AVERAGE,
            "max_critical_issues": 0,
            "dimensions": list(DIMENSIONS),
        },
        "last_verdict": "",
        "last_scores": {},
        "history": [],
    }


def load_state(repo: Path) -> dict:
    path = repo / STATE_REL
    state = _default_state()
    if path.exists():
        raw = json.loads(path.read_text())
        qb = {**state["quality_bar"], **(raw.get("quality_bar") or {})}
        state.update(raw)
        state["quality_bar"] = qb
    return state


def save_state(repo: Path, state: dict) -> Path:
    path = repo / STATE_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    os.replace(tmp, path)
    return path


def _load_runtime() -> dict:
    try:
        return json.loads(RUNTIME_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_runtime(project: str, ticket_ref: str) -> None:
    data = _load_runtime()
    data[project] = {"active_ticket": ticket_ref, "updated_at": time.time()}
    RUNTIME_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = RUNTIME_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, RUNTIME_FILE)


def evaluate_quality(
    scores: dict,
    verdict: str,
    round_num: int,
    state: dict,
    critical_issues: int = 0,
) -> dict:
    """Validate Critic scores and enforce the quality bar & min_rounds safeguard."""
    norm_verdict = (verdict or "").strip().upper()
    if norm_verdict not in ("REVISE", "EXTRAORDINARY"):
        raise ValueError(f"verdict must be REVISE or EXTRAORDINARY, got {verdict!r}")
    if critical_issues < 0:
        raise ValueError("critical_issues cannot be negative")

    cleaned: dict[str, float] = {}
    for dim in DIMENSIONS:
        if dim not in scores:
            raise ValueError(f"missing score dimension {dim!r}")
        val = float(scores[dim])
        if not (1.0 <= val <= 10.0):
            raise ValueError(f"score for {dim!r} must be between 1 and 10, got {val}")
        cleaned[dim] = round(val, 2)

    avg = round(sum(cleaned.values()) / len(DIMENSIONS), 2)
    min_score = min(cleaned.values())
    qb = state.get("quality_bar") or {}
    req_dim = float(qb.get("min_dimension_score", DEFAULT_MIN_SCORE))
    req_avg = float(qb.get("min_average_score", DEFAULT_MIN_AVERAGE))
    max_crit = int(qb.get("max_critical_issues", 0))
    min_rounds = max(1, int(state.get("min_rounds", DEFAULT_MIN_ROUNDS)))

    failures: list[str] = []
    if round_num < min_rounds:
        failures.append(f"round {round_num} < min_rounds {min_rounds}")
    if min_score < req_dim:
        failures.append(f"lowest dimension {min_score} < {req_dim}")
    if avg < req_avg:
        failures.append(f"average score {avg} < {req_avg}")
    if critical_issues > max_crit:
        failures.append(f"critical_issues {critical_issues} > {max_crit}")

    if norm_verdict == "EXTRAORDINARY" and not failures:
        return {
            "requested_verdict": norm_verdict,
            "effective_verdict": "EXTRAORDINARY",
            "passed": True,
            "average": avg,
            "min_score": min_score,
            "scores": cleaned,
            "critical_issues": critical_issues,
            "reason": "quality bar met",
        }
    reason = (
        "downgraded to REVISE (" + "; ".join(failures) + ")"
        if norm_verdict == "EXTRAORDINARY"
        else "critic requested revisions"
    )
    return {
        "requested_verdict": norm_verdict,
        "effective_verdict": "REVISE",
        "passed": False,
        "average": avg,
        "min_score": min_score,
        "scores": cleaned,
        "critical_issues": critical_issues,
        "reason": reason,
    }


def _git(repo: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )


def verify_clean_and_pushed(repo: Path, *, fetch: bool = True) -> tuple[bool, str]:
    """Ensure the repo has no uncommitted changes and HEAD is pushed to origin/dev."""
    st = _git(repo, "status", "--porcelain")
    if st.returncode != 0:
        return False, f"git status failed: {st.stderr.strip()}"
    if st.stdout.strip():
        return False, f"uncommitted changes in {repo}:\n{st.stdout.strip()[:400]}"

    head = _git(repo, "rev-parse", "--short", "HEAD")
    if head.returncode != 0:
        return False, f"cannot read HEAD: {head.stderr.strip()}"
    sha = head.stdout.strip()

    if fetch:
        _git(repo, "fetch", "origin", "dev", timeout=60)
    anc = _git(repo, "merge-base", "--is-ancestor", "HEAD", "origin/dev")
    if anc.returncode != 0:
        return False, f"HEAD ({sha}) is not pushed to origin/dev yet; merge to dev and run `git push origin dev` first"
    return True, sha


def commit_and_push_dev(repo: Path, message: str, paths: list[str] | None = None) -> str:
    """Stage paths (or all changes), commit if needed, and push current HEAD/dev to origin dev."""
    if paths:
        add = _git(repo, "add", "--", *paths)
    else:
        add = _git(repo, "add", "-A")
    if add.returncode != 0:
        raise RuntimeError(f"git add failed: {add.stderr.strip()}")
    diff = _git(repo, "diff", "--cached", "--quiet")
    if diff.returncode != 0:
        has_name = bool(_git(repo, "config", "user.name").stdout.strip())
        has_email = bool(_git(repo, "config", "user.email").stdout.strip())
        cfg_args = []
        if not has_name:
            cfg_args += ["-c", "user.name=Sanjarbek17"]
        if not has_email:
            cfg_args += ["-c", "user.email=sanjarsaidov173@gmail.com"]
        c = _git(repo, *cfg_args, "commit", "-m", message)
        if c.returncode != 0:
            raise RuntimeError(f"git commit failed: {c.stderr.strip()}")
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch == "dev":
        p = _git(repo, "push", "origin", "dev", timeout=120)
        if p.returncode != 0:
            raise RuntimeError(f"git push origin dev failed: {p.stderr.strip()}")
    return _git(repo, "rev-parse", "--short", "HEAD").stdout.strip()


def _board_cli() -> list[str]:
    return [str(HERE / ".venv/bin/python"), str(HERE / "scripts/board.py")]


def _run_board_cli(argv: list[str], stdin: str = "") -> str:
    r = subprocess.run(
        [*_board_cli(), *argv],
        cwd=str(HERE),
        input=stdin,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip() or f"board.py {argv[0]} failed")
    return r.stdout.strip()


def _open_loop_ticket(project: str, ignore_ref: str = "") -> str:
    """Return ref of an active Queued/Working story-loop ticket on `project`, if any."""
    ignore = (ignore_ref or "").strip().lower()
    if not relay.target():
        for t in localboard.tickets(project):
            if t.ref.lower() == ignore:
                continue
            if t.title.startswith(TITLE_PREFIX) and t.jarvis in ("Queued", "Working"):
                return t.ref
        tracked = (_load_runtime().get(project) or {}).get("active_ticket", "")
        if tracked and tracked.lower() != ignore:
            t = localboard.get(tracked)
            if t and t.jarvis in ("Queued", "Working"):
                return t.ref
        return ""
    out = _run_board_cli(["list", project])
    for line in out.splitlines():
        ref = line.split(" ", 1)[0].strip().lower()
        if not ref or ref == ignore:
            continue
        if TITLE_PREFIX in line and ("Jarvis Queued" in line or "Jarvis Working" in line):
            return ref
    return ""


def _add_board_ticket(project: str, title: str, body: str, after: str = "", by_sanjar: bool = False) -> str:
    if not relay.target():
        if after and not localboard.get(after):
            raise RuntimeError(f"blocker ticket {after!r} not found")
        t = localboard.add_ticket(project, title, body, queued=True, after=after.strip().lower(), by_sanjar=by_sanjar)
        ref = t.ref
    else:
        argv = ["add", project, title, "--text-file", "-", "--queue"]
        if after.strip():
            argv += ["--after", after.strip().lower()]
        if by_sanjar:
            argv += ["--by-sanjar"]
        ref = _run_board_cli(argv, stdin=body).splitlines()[-1].strip()
    if app_chat := os.environ.get("JARVIS_APP_CHAT", "").strip():
        origin.set(ref, {"channel": "app", "chat": app_chat})
    return ref


def _validate_writer_outputs(repo: Path) -> None:
    missing = [p for p in REQUIRED_MD_FILES if not (repo / p).exists() or not (repo / p).read_text().strip()]
    if missing:
        raise ValueError(f"missing or empty required markdown files: {', '.join(missing)}")
    scenarios = sorted((repo / "game-design/scenarios").glob("*.md"))
    if not scenarios or not any(s.read_text().strip() for s in scenarios):
        raise ValueError("at least one non-empty scenario markdown file is required in game-design/scenarios/")


def build_writer_prompt(state: dict) -> str:
    r, max_r = state["round"], state["max_rounds"]
    focus = state.get("focus") or "Upgrade the full story arc, scenarios, and game-improvement ideas to extraordinary quality."
    prev_review = f"game-design/reviews/round-{r - 1:02d}.md" if r > 1 else ""
    cli = f"{HERE / '.venv/bin/python'} {HERE / 'scripts/story_loop.py'}"
    review_line = (
        f"- **MUST READ FIRST:** `{prev_review}` (address EVERY weakness, plot hole, and suggestion from the Critic!).\n"
        if prev_review
        else "- First draft round: build boldly on the baseline while preserving Scenario 01 compatibility.\n"
    )
    return f"""You are the **Story & Game Design Writer** for Echoes of the Valley (Round {r}/{max_r}).

Goal: {focus}

1. Read context carefully:
   - `AGENTS.md`, `Web/scene01.js`, `Web/game.js`
   - `game-design/README.md`, `game-design/rubric.md`
   - All files in `game-design/` (`00-overview.md`, `world-and-characters.md`, `vocabulary.md`, `scenarios/*.md`, `game-ideas.md`)
{review_line}2. Write / upgrade the markdown files under `game-design/`:
   - `game-design/00-overview.md` & `game-design/world-and-characters.md`: rich, emotionally resonant narrative, characters, red knotted cord & crest mystery, strict historical Japan grounding (NO magic).
   - `game-design/vocabulary.md`: strict scenario-gated Japanese vocabulary progression (NPCs may ONLY use words introduced up to the current scenario).
   - `game-design/scenarios/*.md`: vivid, playable beat-by-beat scenarios (`01` through `09` and beyond) with sensory staging, warm physical comedy, zero soft-locks.
   - `game-design/game-ideas.md`: concrete, creative, asset-aware ideas to make the game unforgettable in Three.js WebGL + Blender/CC0 pipeline.
   - Do **NOT** create or modify files in `game-design/reviews/` (those belong exclusively to the Critic).
3. Record your step, commit, merge to `dev` (if on a worktree/branch), and push `origin dev`:
   ```bash
   {cli} record-writer --repo . --summary "<1-line summary of story & idea upgrades>"
   ```
   Then stage, commit, merge into `dev`, and `git push origin dev`.
4. After `git push origin dev` succeeds and `git status` is clean, queue the Critic worker:
   ```bash
   {cli} queue-next --repo .
   ```
   (It automatically chains the Round {r} Critic with `--after "$JARVIS_OWNER"`.)"""


def build_critic_prompt(state: dict) -> str:
    r, max_r, min_r = state["round"], state["max_rounds"], state["min_rounds"]
    review_path = f"game-design/reviews/round-{r:02d}.md"
    prev_review = f"game-design/reviews/round-{r - 1:02d}.md" if r > 1 else ""
    cli = f"{HERE / '.venv/bin/python'} {HERE / 'scripts/story_loop.py'}"
    prev_line = (
        f"- Compare against `{prev_review}` and verify whether the Writer actually fixed prior critiques or merely patched symptoms.\n"
        if prev_review
        else ""
    )
    return f"""You are the **Independent Story & Game Design Critic** for Echoes of the Valley (Round {r}/{max_r}).
You are running in a fresh worker context with zero prior bias. Be demanding, specific, and honest — never rubber-stamp mediocre or cliché writing.

1. Read everything carefully:
   - `AGENTS.md`, `Web/scene01.js`, `Web/game.js`
   - `game-design/rubric.md` (the 6 scoring dimensions and pass bar)
   - Every markdown file in `game-design/` (`00-overview.md`, `world-and-characters.md`, `vocabulary.md`, `scenarios/*.md`, `game-ideas.md`)
{prev_line}2. Write your structured critique ONLY to `{review_path}` (do NOT edit story/scenario/idea files yourself):
   - Score each of the 6 dimensions from 1 to 10 with concrete citations:
     `story_depth`, `scenario_craft`, `language_pedagogy`, `game_ideas`, `cohesion_consistency`, `extraordinary_factor`
   - Check hard constraints: zero magic, strict `vocabulary.md` gating per scenario, zero soft-locks, realistic asset/Three.js scope.
   - List top specific weaknesses, flat beats, inconsistencies, or missed opportunities, plus bold concrete upgrades for the Writer.
   - Issue verdict `EXTRAORDINARY` only if ALL 6 scores >= 9.0, average >= 9.2, critical issues == 0, and round >= {min_r}; otherwise issue `REVISE`.
3. Record your review (`record-critic` enforces the rubric and `max_rounds={max_r}` safeguard):
   ```bash
   {cli} record-critic --repo . \\
     --verdict REVISE \\
     --scores '{{"story_depth":7,"scenario_craft":7,"language_pedagogy":8,"game_ideas":7,"cohesion_consistency":8,"extraordinary_factor":7}}' \\
     --critical-issues 0 \\
     --review-file {review_path} \\
     --summary "<1-line summary of verdict and top critique>"
   ```
4. Commit `{review_path}` and `game-design/story-loop.json`, merge into `dev`, and `git push origin dev`.
5. After `git push origin dev` succeeds and `git status` is clean, advance the loop:
   ```bash
   {cli} queue-next --repo .
   ```
   (If `REVISE` and round < {max_r}, it queues Round {r + 1} Writer with `--after "$JARVIS_OWNER"`; if `EXTRAORDINARY` or max rounds reached, it finishes the loop cleanly.)"""


def start_loop(
    repo: Path | None = None,
    *,
    project: str = DEFAULT_PROJECT,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    min_rounds: int = DEFAULT_MIN_ROUNDS,
    focus: str = "",
    commit_and_push: bool = True,
    by_sanjar: bool = False,
) -> dict:
    """Initialize and queue Round 1 Writer ticket for the story loop."""
    repo = (repo or default_repo(project)).resolve()
    if not (repo / ".git").exists():
        raise ValueError(f"{repo} is not a git repository")
    if not (1 <= max_rounds <= HARD_MAX_ROUNDS):
        raise ValueError(f"max_rounds must be between 1 and {HARD_MAX_ROUNDS}, got {max_rounds}")
    if not (1 <= min_rounds <= max_rounds):
        raise ValueError(f"min_rounds must be between 1 and max_rounds ({max_rounds}), got {min_rounds}")

    if active := _open_loop_ticket(project):
        raise RuntimeError(f"story loop already has an active ticket ({active}) on {project}")

    state = load_state(repo)
    state["project"] = project
    state["status"] = "running"
    state["round"] = 1
    state["max_rounds"] = max_rounds
    state["min_rounds"] = min_rounds
    state["phase"] = "writer"
    state["focus"] = focus.strip()
    state["last_verdict"] = ""
    state["last_scores"] = {}
    state["history"] = []
    save_state(repo, state)

    sha = ""
    if commit_and_push:
        sha = commit_and_push_dev(repo, "story-loop: start round 1 writer-critic cycle", [str(STATE_REL)])

    title = f"{TITLE_PREFIX} R1/{max_rounds}] Writer: craft & expand Echo Valley story, scenarios & game ideas"
    ref = _add_board_ticket(project, title, build_writer_prompt(state), by_sanjar=by_sanjar)
    _save_runtime(project, ref)
    return {"ok": True, "ticket_ref": ref, "round": 1, "max_rounds": max_rounds, "commit": sha}


def record_writer(repo: Path, summary: str, commit_sha: str = "") -> dict:
    """Record completion of the Writer phase and advance state to Critic for the same round."""
    repo = repo.resolve()
    state = load_state(repo)
    if state.get("status") != "running" or state.get("phase") != "writer":
        raise RuntimeError(f"cannot record-writer when status={state.get('status')!r}, phase={state.get('phase')!r}")
    _validate_writer_outputs(repo)

    r = int(state["round"])
    entry = {
        "round": r,
        "role": "writer",
        "ticket_ref": os.environ.get("JARVIS_OWNER", ""),
        "commit": commit_sha or _git(repo, "rev-parse", "--short", "HEAD").stdout.strip(),
        "summary": summary.strip(),
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    state.setdefault("history", []).append(entry)
    state["phase"] = "critic"
    save_state(repo, state)
    return {"ok": True, "round": r, "next_phase": "critic"}


def record_critic(
    repo: Path,
    *,
    verdict: str,
    scores: dict,
    review_file: str,
    summary: str,
    critical_issues: int = 0,
    commit_sha: str = "",
) -> dict:
    """Record Critic review, enforce rubric/max-rounds safeguard, and advance or close loop."""
    repo = repo.resolve()
    state = load_state(repo)
    if state.get("status") != "running" or state.get("phase") != "critic":
        raise RuntimeError(f"cannot record-critic when status={state.get('status')!r}, phase={state.get('phase')!r}")

    rev_path = (repo / review_file).resolve()
    if repo.resolve() not in rev_path.parents or not rev_path.exists() or not rev_path.read_text().strip():
        raise ValueError(f"review file missing or empty: {review_file}")

    r = int(state["round"])
    max_r = min(HARD_MAX_ROUNDS, int(state.get("max_rounds", DEFAULT_MAX_ROUNDS)))
    eval_res = evaluate_quality(scores, verdict, r, state, critical_issues=critical_issues)

    entry = {
        "round": r,
        "role": "critic",
        "ticket_ref": os.environ.get("JARVIS_OWNER", ""),
        "commit": commit_sha or _git(repo, "rev-parse", "--short", "HEAD").stdout.strip(),
        "review_file": review_file,
        "scores": eval_res["scores"],
        "average": eval_res["average"],
        "min_score": eval_res["min_score"],
        "critical_issues": critical_issues,
        "requested_verdict": eval_res["requested_verdict"],
        "verdict": eval_res["effective_verdict"],
        "reason": eval_res["reason"],
        "summary": summary.strip(),
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    state.setdefault("history", []).append(entry)
    state["last_verdict"] = eval_res["effective_verdict"]
    state["last_scores"] = eval_res["scores"]

    if eval_res["passed"]:
        state["status"] = "passed"
        state["phase"] = "done"
    elif r >= max_r:
        state["status"] = "max_rounds"
        state["phase"] = "done"
    else:
        state["round"] = r + 1
        state["phase"] = "writer"

    save_state(repo, state)
    return {
        "ok": True,
        "round": r,
        "status": state["status"],
        "next_phase": state["phase"],
        "next_round": state["round"],
        "evaluation": eval_res,
    }


def queue_next(repo: Path, *, after_ref: str = "", skip_git_check: bool = False) -> dict:
    """Queue the next Writer or Critic ticket after verifying clean/pushed git state."""
    repo = repo.resolve()
    state = load_state(repo)
    project = state.get("project") or DEFAULT_PROJECT
    status = state.get("status", "idle")
    phase = state.get("phase", "done")
    if status != "running" or phase not in ("writer", "critic"):
        return {"ok": True, "queued": False, "status": status, "phase": phase, "reason": f"loop is {status}"}

    blocker = (after_ref or os.environ.get("JARVIS_OWNER", "")).strip().lower()
    if active := _open_loop_ticket(project, ignore_ref=blocker):
        raise RuntimeError(f"another story loop ticket ({active}) is already open on {project}")

    sha = ""
    if not skip_git_check:
        ok, detail = verify_clean_and_pushed(repo)
        if not ok:
            raise RuntimeError(detail)
        sha = detail

    r, max_r = int(state["round"]), int(state["max_rounds"])
    if phase == "critic":
        title = f"{TITLE_PREFIX} R{r}/{max_r}] Critic: review Echo Valley story, scenarios & game ideas"
        body = build_critic_prompt(state)
    else:
        title = f"{TITLE_PREFIX} R{r}/{max_r}] Writer: revise Echo Valley story & ideas from R{r - 1} critique"
        body = build_writer_prompt(state)

    ref = _add_board_ticket(project, title, body, after=blocker)
    _save_runtime(project, ref)
    return {"ok": True, "queued": True, "ticket_ref": ref, "round": r, "phase": phase, "commit": sha}


def stop_loop(repo: Path | None = None, *, project: str = DEFAULT_PROJECT, reason: str = "stopped by user") -> dict:
    repo = (repo or default_repo(project)).resolve()
    state = load_state(repo)
    state["status"] = "stopped"
    state["phase"] = "done"
    state.setdefault("history", []).append({
        "round": state.get("round", 0),
        "role": "system",
        "summary": reason.strip() or "stopped",
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    save_state(repo, state)
    return {"ok": True, "status": "stopped", "round": state.get("round", 0)}


def status_text(repo: Path | None = None, *, project: str = DEFAULT_PROJECT) -> str:
    repo = (repo or default_repo(project)).resolve()
    if not (repo / STATE_REL).exists():
        return f"No story loop configured in {repo} (missing {STATE_REL})."
    s = load_state(repo)
    active = _open_loop_ticket(s.get("project") or project)
    lines = [
        f"Echoes of the Valley story loop: status={s['status']}, round={s['round']}/{s['max_rounds']} "
        f"(min_rounds={s['min_rounds']}), phase={s['phase']}"
    ]
    if active:
        lines.append(f"Active ticket: {active}")
    if s.get("last_verdict"):
        scores = ", ".join(f"{k}={v}" for k, v in (s.get("last_scores") or {}).items())
        lines.append(f"Last verdict: {s['last_verdict']}" + (f" ({scores})" if scores else ""))
    if s.get("history"):
        last = s["history"][-1]
        lines.append(f"Last step: R{last.get('round')} {last.get('role')} — {last.get('summary', '')}")
    return "\n".join(lines)
