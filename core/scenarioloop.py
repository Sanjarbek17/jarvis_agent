"""Scenario 01 Unity HDRP Builder-Critic loop controller for Echoes of the Valley.

Coordinates alternating Jarvis worker tickets pinned to `satira` (where Unity 6 6000.0.40f1
HDRP is installed) on the Echoes of the Valley board:
  Critic (R1 audit of 9527fe0 build) -> Builder (HDRP fixes, scripted beat playtest,
  fresh beat screenshots, commit/merge to dev & push) -> Critic (R2 audit) -> ...
until Scenario 01 passes with 0 critical issues and extraordinary fidelity (`EXTRAORDINARY`
at round >= min_rounds), then queues a Finalize ticket to package the standalone playable
Scenario 01 build on `satira` and notify Sanjar on Telegram (Scenario 01 ONLY).
"""
import json
import os
import time
from pathlib import Path

from . import board, localboard, origin, relay, storyloop
from .config import HERE, NODE_NAME, STATE, node_home

DEFAULT_PROJECT = storyloop.DEFAULT_PROJECT
DEFAULT_HOST = "satira"
STATE_REL = Path("game-design/scenario01-loop.json")
REVIEWS_DIR_REL = Path("game-design/scenario01-reviews")
SCREENSHOTS_DIR_REL = Path("Screenshots")
REQUIRED_UNITY_FILES = (
    "Assets/Scenes/Scenario01.unity",
    "Assets/Scripts/Scenario01Controller.cs",
    "Assets/Editor/Scenario01Builder.cs",
)
DIMENSIONS = (
    "visual_realism_hdrp",
    "story_fidelity",
    "language_pedagogy",
    "gameplay_playtest",
    "ui_notebook_craft",
    "extraordinary_factor",
)
HARD_MAX_ROUNDS = 10
DEFAULT_MAX_ROUNDS = 6
DEFAULT_MIN_ROUNDS = 2
DEFAULT_MIN_SCORE = 9.0
DEFAULT_MIN_AVERAGE = 9.2
MIN_SCREENSHOTS = 3
RUNTIME_FILE = STATE / "scenario01_loop_runtime.json"
TITLE_PREFIX = "[Scenario 01 Loop"
UNITY_EDITOR_BIN = "/home/satira/Unity/Hub/Editor/6000.0.40f1/Editor/Unity"


def default_repo(project: str = DEFAULT_PROJECT) -> Path:
    return storyloop.default_repo(project)


def _default_state(project: str = DEFAULT_PROJECT, host: str = DEFAULT_HOST) -> dict:
    return {
        "project": project,
        "scenario": "01-wake-up-farm",
        "host": host,
        "status": "idle",
        "round": 0,
        "max_rounds": DEFAULT_MAX_ROUNDS,
        "min_rounds": DEFAULT_MIN_ROUNDS,
        "phase": "critic",
        "focus": "",
        "quality_bar": {
            "min_dimension_score": DEFAULT_MIN_SCORE,
            "min_average_score": DEFAULT_MIN_AVERAGE,
            "max_critical_issues": 0,
            "dimensions": list(DIMENSIONS),
        },
        "last_verdict": "",
        "last_scores": {},
        "final_build": {},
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
    """Validate Critic scores and enforce the Scenario 01 quality bar & min_rounds safeguard."""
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


def _open_loop_ticket(project: str, ignore_ref: str = "") -> str:
    """Return ref of an active Queued/Working Scenario 01 loop ticket on `project`, if any."""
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
    out = storyloop._run_board_cli(["list", project])
    for line in out.splitlines():
        ref = line.split(" ", 1)[0].strip().lower()
        if not ref or ref == ignore:
            continue
        if TITLE_PREFIX in line and ("Jarvis Queued" in line or "Jarvis Working" in line):
            return ref
    return ""


def _add_board_ticket(project: str, title: str, body: str, *, after: str = "", host: str = DEFAULT_HOST,
                      by_sanjar: bool = False) -> str:
    clean_h = board.clean_host(host) if host else ""
    if not relay.target():
        if after and not localboard.get(after):
            raise RuntimeError(f"blocker ticket {after!r} not found")
        t = localboard.add_ticket(
            project, title, body, queued=True, after=after.strip().lower(), host=clean_h, by_sanjar=by_sanjar
        )
        ref = t.ref
    else:
        argv = ["add", project, title, "--text-file", "-", "--queue"]
        if after.strip():
            argv += ["--after", after.strip().lower()]
        if clean_h:
            argv += ["--host", clean_h]
        if by_sanjar:
            argv += ["--by-sanjar"]
        ref = storyloop._run_board_cli(argv, stdin=body).splitlines()[-1].strip()
    if app_chat := os.environ.get("JARVIS_APP_CHAT", "").strip():
        origin.set(ref, {"channel": "app", "chat": app_chat})
    return ref


def _jarvis_root_for_host(host: str) -> Path:
    h = (host or DEFAULT_HOST).strip().lower()
    if h == NODE_NAME:
        return HERE
    if h == "mac":
        return Path.home() / "dev/side_project/projects/jarvis"
    return Path(node_home(h)) / "dev/side_project/projects/jarvis"


def _validate_builder_outputs(repo: Path, screenshots: list[str] | None = None) -> list[str]:
    missing = [p for p in REQUIRED_UNITY_FILES if not (repo / p).exists() or not (repo / p).read_text().strip()]
    if missing:
        raise ValueError(f"missing or empty required Unity files: {', '.join(missing)}")
    if screenshots:
        resolved: list[str] = []
        for rel in screenshots:
            p = (repo / rel).resolve()
            if repo.resolve() not in p.parents or not p.is_file() or p.stat().st_size == 0:
                raise ValueError(f"screenshot missing or empty: {rel}")
            resolved.append(rel)
        return resolved
    shots_dir = repo / SCREENSHOTS_DIR_REL
    pngs = sorted(p for p in shots_dir.glob("*.png") if p.is_file() and p.stat().st_size > 0) if shots_dir.is_dir() else []
    if len(pngs) < MIN_SCREENSHOTS:
        raise ValueError(
            f"expected at least {MIN_SCREENSHOTS} non-empty PNG screenshots in {SCREENSHOTS_DIR_REL}/, found {len(pngs)}"
        )
    return [str(p.relative_to(repo)) for p in pngs]


def build_critic_prompt(state: dict) -> str:
    r, max_r, min_r = state["round"], state["max_rounds"], state["min_rounds"]
    host = state.get("host") or DEFAULT_HOST
    jroot = _jarvis_root_for_host(host)
    cli = f"{jroot / '.venv/bin/python'} {jroot / 'scripts/scenario_loop.py'}"
    notify_cli = f"{jroot / '.venv/bin/python'} {jroot / 'scripts/send_message.py'}"
    review_path = f"{REVIEWS_DIR_REL.as_posix()}/round-{r:02d}.md"
    prev_review = f"{REVIEWS_DIR_REL.as_posix()}/round-{r - 1:02d}.md" if r > 1 else ""
    focus = state.get("focus") or "Audit Scenario 01 Unity 6 HDRP build strictly for visual realism, story/pedagogy fidelity, scripted playtest coverage, and zero soft-locks."
    prev_line = (
        f"- **Compare against `{prev_review}`**: verify whether the Builder truly fixed every prior critique and re-captured fresh screenshots.\n"
        if prev_review
        else "- **Baseline audit**: inspect the current Scenario 01 HDRP scene & screenshots seeded from commit `9527fe0`.\n"
    )
    return f"""You are the **Independent Scenario 01 Unity HDRP Critic** for Echoes of the Valley (Round {r}/{max_r}, pinned to `{host}`).
You run in a fresh worker context. Be demanding, specific, and strictly honest — never rubber-stamp clipping, floating props, missing story beats, rigid T-poses, or soft-locks.

**Scope Rule (CRITICAL):** Audit **Scenario 01 ONLY (`01-wake-up-farm.md`)**. Do NOT request or start Scenario 02+ work.

Goal: {focus}

1. Read & inspect everything on `{host}`:
   - `AGENTS.md` (Unity 6 `6000.0.40f1` HDRP quality floor, CC0/real GLBs only, zero primitive stand-ins, grounded historical Japan with ZERO magic, concise honesty)
   - `game-design/scenarios/01-wake-up-farm.md` (all 9 beats: `awakening`, `stranger`, `table`, `point`, `curiosity`, `speech`, `clue`, `dream`, `unlock`; sword calluses, red wrist cord, Charcoal Notebook + willow charcoal stub + `[Player Name]` unwritten cover, loose floorboard with whetstone oil stain, torn sleeve crest scrap, forgiving `chawan` flip & silent `Tilt` comedy, zero soft-locks)
   - `game-design/vocabulary.md` (strict Scenario 01 gate: `mizu`, `kome`, `chawan` ONLY — Triad anchors: gesture + acoustic cue + sketch)
   - Unity files: `Assets/Scenes/Scenario01.unity`, `Assets/Editor/Scenario01Builder.cs`, `Assets/Scripts/Scenario01Controller.cs`, `Assets/Settings/Scenario01HDRPProfile.asset`
   - **Visually inspect ALL PNGs under `Screenshots/`** using `read_file`! Look closely at poses, table/floor contact, wall enclosure, lighting/exposure, props, and HUD legibility.
{prev_line}2. Write your structured audit ONLY to `{review_path}` (do NOT modify `.cs`, `.unity`, or asset files yourself):
   - Score each of the 6 dimensions from 1 to 10 with concrete file/screenshot citations:
     `visual_realism_hdrp`, `story_fidelity`, `language_pedagogy`, `gameplay_playtest`, `ui_notebook_craft`, `extraordinary_factor`
   - Count `critical_issues` (any floating/clipping defect, missing core beat/prop, ungrounded magic, vocabulary gate break, soft-lock, missing scripted playtest verification, or non-rigged/broken character pose).
   - List concrete, actionable fixes for the Unity Builder if anything is below 9.0 or has critical issues.
   - Issue verdict `EXTRAORDINARY` **ONLY** if ALL 6 scores >= 9.0, average >= 9.2, `critical_issues == 0`, and `round >= {min_r}`; otherwise issue `REVISE`.
3. Record your audit (`record-critic` enforces the bar and `max_rounds={max_r}` safeguard):
   ```bash
   {cli} record-critic --repo . \\
     --verdict REVISE \\
     --scores '{{"visual_realism_hdrp":7,"story_fidelity":7,"language_pedagogy":8,"gameplay_playtest":7,"ui_notebook_craft":7,"extraordinary_factor":7}}' \\
     --critical-issues 1 \\
     --review-file {review_path} \\
     --summary "<1-line summary of verdict and top issues>"
   ```
4. Commit `{review_path}` and `{STATE_REL.as_posix()}`, merge your ticket branch into `dev`, and `git push origin dev`.
5. Verify `git status` is clean, then advance the loop:
   ```bash
   {cli} queue-next --repo .
   ```
   - If `REVISE` and `round < {max_r}`: queues Round {r} Builder on `{host}` with `--after "$JARVIS_OWNER"`.
   - If `EXTRAORDINARY` (passed): queues Finalize & Notify on `{host}` with `--after "$JARVIS_OWNER"`.
   - If `max_rounds` is hit: send Sanjar a short Telegram note via `{notify_cli}` summarizing the final scores and pointing to `{review_path}`."""


def build_builder_prompt(state: dict) -> str:
    r, max_r = state["round"], state["max_rounds"]
    host = state.get("host") or DEFAULT_HOST
    jroot = _jarvis_root_for_host(host)
    cli = f"{jroot / '.venv/bin/python'} {jroot / 'scripts/scenario_loop.py'}"
    review_path = f"{REVIEWS_DIR_REL.as_posix()}/round-{r:02d}.md"
    return f"""You are the **Scenario 01 Unity 6 HDRP Builder** for Echoes of the Valley (Round {r}/{max_r}, pinned to `{host}`).

**Scope Rule (CRITICAL):** Build & polish **Scenario 01 ONLY (`01-wake-up-farm.md`)**. Do NOT start Scenario 02 or add Scenario 02 scenes/code.
**GPU Service Rule:** Never stop or modify live GPU services (`tritonserver`, etc.) running on `{host}`.

1. **MUST READ FIRST:** `{review_path}` — address EVERY critical issue, visual defect, missing beat/prop, animation issue, and UX/audio critique from the Critic!
2. Read context:
   - `AGENTS.md`, `game-design/scenarios/01-wake-up-farm.md`, `game-design/vocabulary.md`
   - `Assets/Editor/Scenario01Builder.cs`, `Assets/Scripts/Scenario01Controller.cs`, `Assets/Settings/Scenario01HDRPProfile.asset`
3. Make clean, grounded Unity 6 HDRP edits:
   - Reuse existing CC0 GLBs (`Assets/Models/*.glb`, `Art/`) or fetch free CC0 models if truly required — **never** build primitive cube/sphere stand-ins or custom models from scratch (`AGENTS.md`).
   - Strictly enforce `vocabulary.md` Scenario 01 gate (`mizu`, `kome`, `chawan` ONLY), zero magic, zero soft-locks, and warm physical comedy (`chawan` 180° flip, silent head-tilt).
   - Ensure `Assets/Scenes/Scenario01.unity` is rebuilt and saved cleanly via `Scenario01Builder`.
4. Run **Unity 6 (`6000.0.40f1`) batchmode build, scripted beat playtest, and fresh screenshots** on `{host}`:
   - Unity Editor binary: `{UNITY_EDITOR_BIN}`
   - Run with `DISPLAY=:1` (Xorg + RTX 5060 Ti; do **NOT** pass `-nographics` when rendering HDRP screenshots) and wrap in `timeout 240`. Check `ps aux | grep Unity` first so no Editor locks `Temp/UnityLockfile`.
   - Ensure `Scenario01Builder.cs` has an automated scripted beat playtest method (run via `-executeMethod`) that steps through ALL 9 beats (`Awakening` → `Stranger` → `Table` → `Point` (`mizu`/`kome`/`chawan`) → `Curiosity` (`cord`/`board`/`door`) → `Speech` (`chawan` flip, silent `Tilt`, `mizu`/`kome` pass) → `Clue` → `Dream` → `Unlock`), asserts zero errors/soft-locks, and saves fresh PNG screenshots covering key beats under `Screenshots/`!
   - **Visually inspect your new PNGs in `Screenshots/`** with `read_file` to confirm every fix looks grounded, properly lit, and free of clipping/floating before committing.
5. Record your Builder step, commit all changes (Unity scripts/scene/settings/meta + fresh `Screenshots/*.png` + `{STATE_REL.as_posix()}`), merge your ticket branch into `dev`, and push `origin dev`:
   ```bash
   {cli} record-builder --repo . --summary "<1-line summary of HDRP fixes, playtest & fresh screenshots>"
   ```
   Verify `git status` is clean and `HEAD` is pushed to `origin/dev`.
6. Queue the Round {r + 1} Critic on `{host}`:
   ```bash
   {cli} queue-next --repo .
   ```"""


def build_finalize_prompt(state: dict) -> str:
    host = state.get("host") or DEFAULT_HOST
    jroot = _jarvis_root_for_host(host)
    cli = f"{jroot / '.venv/bin/python'} {jroot / 'scripts/scenario_loop.py'}"
    msg_cli = f"{jroot / '.venv/bin/python'} {jroot / 'scripts/send_message.py'}"
    file_cli = f"{jroot / '.venv/bin/python'} {jroot / 'scripts/send_file.py'}"
    r = state.get("round", 0)
    scores = state.get("last_scores") or {}
    score_line = ", ".join(f"{k}={v}" for k, v in scores.items()) or "all >= 9.0"
    return f"""You are the **Scenario 01 Final Packager & Notifier** for Echoes of the Valley (pinned to `{host}`).
Scenario 01 passed the Critic audit at Round {r} (`EXTRAORDINARY`, 0 critical issues: {score_line})!

**Scope Rule:** Package **Scenario 01 ONLY** (do NOT start Scenario 02). Never stop or modify live GPU services on `{host}`.

1. **Package the playable Scenario 01 Linux64 product on `{host}`:**
   - Ensure `/Builds/` and `/Build/` are in `.gitignore` so large build binaries are never committed to git.
   - Add/use a batchmode build method in `Assets/Editor/Scenario01Builder.cs` (e.g. `BuildStandaloneLinux64`) that builds `BuildTarget.StandaloneLinux64` with ONLY `Assets/Scenes/Scenario01.unity` to `/home/satira/echoes-scenario01-build/EchoesOfTheValley_Scenario01.x86_64` (using `{UNITY_EDITOR_BIN}` with `DISPLAY=:1` and `timeout 300`).
   - Also create a convenient `/home/satira/echoes-scenario01-build/run_scenario01.sh` launcher and a `.tar.gz` archive (e.g. `/home/satira/echoes-scenario01-build/EchoesOfTheValley_Scenario01_linux64.tar.gz`) if disk allows.
   - Smoke-test the built executable briefly (`timeout 15` with `DISPLAY=:1` and `-logFile /tmp/s01_player.log`) to confirm it launches cleanly with zero fatal errors, then close it cleanly so it doesn't linger.
2. **Record finalization & update `dev`:**
   - Run:
     ```bash
     {cli} record-finalized --repo . \\
       --build-path "/home/satira/echoes-scenario01-build/EchoesOfTheValley_Scenario01.x86_64" \\
       --notified \\
       --summary "<1-line summary of packaged Scenario 01 build and smoke check>"
     ```
   - Commit any script/`.gitignore`/`{STATE_REL.as_posix()}` updates, merge to `dev`, and `git push origin dev` (keep `git status` clean).
3. **Notify Sanjar on Telegram:**
   - Send Sanjar a clear, concise Telegram message using:
     ```bash
     {msg_cli} "<concise message: Echoes of the Valley Scenario 01 passed the Builder-Critic loop in Round {r} with 0 critical issues ({score_line}). Packaged playable build is ready on satira at /home/satira/echoes-scenario01-build/EchoesOfTheValley_Scenario01.x86_64 (launch via run_scenario01.sh on RustDesk). Scenario 02 was NOT started.>"
     ```
   - Also send 2–3 final Scenario 01 screenshots from `Screenshots/` using `{file_cli} <png_path> "<caption>"` so Sanjar can see the finished Scenario 01 directly in Telegram."""


def start_loop(
    repo: Path | None = None,
    *,
    project: str = DEFAULT_PROJECT,
    host: str = DEFAULT_HOST,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    min_rounds: int = DEFAULT_MIN_ROUNDS,
    focus: str = "",
    commit_and_push: bool = True,
    by_sanjar: bool = False,
) -> dict:
    """Initialize and immediately queue Round 1 Critic on `satira` for Scenario 01."""
    repo = (repo or default_repo(project)).resolve()
    if not (repo / ".git").exists():
        raise ValueError(f"{repo} is not a git repository")
    clean_h = board.clean_host(host)
    if not clean_h:
        raise ValueError("host must be a valid execution host (e.g. 'satira')")
    if not (1 <= max_rounds <= HARD_MAX_ROUNDS):
        raise ValueError(f"max_rounds must be between 1 and {HARD_MAX_ROUNDS}, got {max_rounds}")
    if not (1 <= min_rounds <= max_rounds):
        raise ValueError(f"min_rounds must be between 1 and max_rounds ({max_rounds}), got {min_rounds}")

    if active := _open_loop_ticket(project):
        raise RuntimeError(f"Scenario 01 loop already has an active ticket ({active}) on {project}")

    state = load_state(repo)
    state["project"] = project
    state["scenario"] = "01-wake-up-farm"
    state["host"] = clean_h
    state["status"] = "running"
    state["round"] = 1
    state["max_rounds"] = max_rounds
    state["min_rounds"] = min_rounds
    state["phase"] = "critic"
    state["focus"] = focus.strip()
    state["last_verdict"] = ""
    state["last_scores"] = {}
    state["final_build"] = {}
    state["history"] = []
    save_state(repo, state)

    sha = ""
    if commit_and_push:
        sha = storyloop.commit_and_push_dev(
            repo, "scenario01-loop: start round 1 critic-builder cycle", [str(STATE_REL)]
        )

    title = f"{TITLE_PREFIX} R1/{max_rounds}] Critic: audit Scenario 01 Unity HDRP build"
    ref = _add_board_ticket(project, title, build_critic_prompt(state), host=clean_h, by_sanjar=by_sanjar)
    _save_runtime(project, ref)
    return {
        "ok": True,
        "ticket_ref": ref,
        "round": 1,
        "max_rounds": max_rounds,
        "phase": "critic",
        "host": clean_h,
        "commit": sha,
    }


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
    """Record Critic audit, enforce rubric/min_rounds/max_rounds, and advance to Builder or Finalize."""
    repo = repo.resolve()
    state = load_state(repo)
    if state.get("status") != "running" or state.get("phase") != "critic":
        raise RuntimeError(
            f"cannot record-critic when status={state.get('status')!r}, phase={state.get('phase')!r}"
        )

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
        "commit": commit_sha or storyloop._git(repo, "rev-parse", "--short", "HEAD").stdout.strip(),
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
        state["phase"] = "finalize"
    elif r >= max_r:
        state["status"] = "max_rounds"
        state["phase"] = "done"
    else:
        state["phase"] = "builder"

    save_state(repo, state)
    return {
        "ok": True,
        "round": r,
        "status": state["status"],
        "next_phase": state["phase"],
        "next_round": state["round"],
        "evaluation": eval_res,
    }


def record_builder(
    repo: Path,
    summary: str,
    *,
    screenshots: list[str] | None = None,
    commit_sha: str = "",
) -> dict:
    """Record completion of Builder fixes/playtest/screenshots and advance to next Critic round."""
    repo = repo.resolve()
    state = load_state(repo)
    if state.get("status") != "running" or state.get("phase") != "builder":
        raise RuntimeError(
            f"cannot record-builder when status={state.get('status')!r}, phase={state.get('phase')!r}"
        )
    shot_list = _validate_builder_outputs(repo, screenshots=screenshots)

    r = int(state["round"])
    entry = {
        "round": r,
        "role": "builder",
        "ticket_ref": os.environ.get("JARVIS_OWNER", ""),
        "commit": commit_sha or storyloop._git(repo, "rev-parse", "--short", "HEAD").stdout.strip(),
        "screenshots": shot_list,
        "summary": summary.strip(),
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    state.setdefault("history", []).append(entry)
    state["round"] = r + 1
    state["phase"] = "critic"
    save_state(repo, state)
    return {"ok": True, "round": r, "next_round": r + 1, "next_phase": "critic", "screenshots": shot_list}


def record_finalized(
    repo: Path,
    *,
    build_path: str = "",
    summary: str = "",
    notified: bool = False,
    commit_sha: str = "",
) -> dict:
    """Record packaging and Telegram notification after Scenario 01 passes."""
    repo = repo.resolve()
    state = load_state(repo)
    if state.get("status") != "passed" or state.get("phase") != "finalize":
        raise RuntimeError(
            f"cannot record-finalized when status={state.get('status')!r}, phase={state.get('phase')!r}"
        )
    entry = {
        "round": int(state.get("round", 0)),
        "role": "finalize",
        "ticket_ref": os.environ.get("JARVIS_OWNER", ""),
        "commit": commit_sha or storyloop._git(repo, "rev-parse", "--short", "HEAD").stdout.strip(),
        "build_path": build_path.strip(),
        "notified": bool(notified),
        "summary": summary.strip(),
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    state.setdefault("history", []).append(entry)
    state["final_build"] = {
        "build_path": build_path.strip(),
        "notified": bool(notified),
        "summary": summary.strip(),
        "finished_at": entry["finished_at"],
    }
    state["phase"] = "done"
    save_state(repo, state)
    return {"ok": True, "status": state["status"], "phase": state["phase"], "final_build": state["final_build"]}


def queue_next(repo: Path, *, after_ref: str = "", skip_git_check: bool = False) -> dict:
    """Queue the next Critic, Builder, or Finalize ticket pinned to `host` after verifying clean/pushed dev."""
    repo = repo.resolve()
    state = load_state(repo)
    project = state.get("project") or DEFAULT_PROJECT
    host = state.get("host") or DEFAULT_HOST
    status = state.get("status", "idle")
    phase = state.get("phase", "done")

    should_queue = (status == "running" and phase in ("critic", "builder")) or (
        status == "passed" and phase == "finalize"
    )
    if not should_queue:
        return {"ok": True, "queued": False, "status": status, "phase": phase, "reason": f"loop is {status}/{phase}"}

    blocker = (after_ref or os.environ.get("JARVIS_OWNER", "")).strip().lower()
    if active := _open_loop_ticket(project, ignore_ref=blocker):
        raise RuntimeError(f"another Scenario 01 loop ticket ({active}) is already open on {project}")

    sha = ""
    if not skip_git_check:
        ok, detail = storyloop.verify_clean_and_pushed(repo)
        if not ok:
            raise RuntimeError(detail)
        sha = detail

    r, max_r = int(state["round"]), int(state["max_rounds"])
    if phase == "critic":
        title = f"{TITLE_PREFIX} R{r}/{max_r}] Critic: audit Scenario 01 Unity HDRP build"
        body = build_critic_prompt(state)
    elif phase == "builder":
        title = f"{TITLE_PREFIX} R{r}/{max_r}] Builder: fix R{r} critique, Unity HDRP playtest & beat screenshots"
        body = build_builder_prompt(state)
    else:
        title = f"{TITLE_PREFIX}] Finalize: package playable Scenario 01 on {host} & notify Sanjar"
        body = build_finalize_prompt(state)

    ref = _add_board_ticket(project, title, body, after=blocker, host=host)
    _save_runtime(project, ref)
    return {"ok": True, "queued": True, "ticket_ref": ref, "round": r, "phase": phase, "host": host, "commit": sha}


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
        return f"No Scenario 01 Builder-Critic loop configured in {repo} (missing {STATE_REL})."
    s = load_state(repo)
    active = _open_loop_ticket(s.get("project") or project)
    lines = [
        f"Echoes of the Valley Scenario 01 loop (host={s.get('host', DEFAULT_HOST)}): "
        f"status={s['status']}, round={s['round']}/{s['max_rounds']} "
        f"(min_rounds={s['min_rounds']}), phase={s['phase']}"
    ]
    if active:
        lines.append(f"Active ticket: {active}")
    if s.get("last_verdict"):
        scores = ", ".join(f"{k}={v}" for k, v in (s.get("last_scores") or {}).items())
        lines.append(f"Last verdict: {s['last_verdict']}" + (f" ({scores})" if scores else ""))
    if fb := s.get("final_build"):
        lines.append(f"Final build: {fb.get('build_path', '')} (notified={fb.get('notified', False)})")
    if s.get("history"):
        last = s["history"][-1]
        lines.append(f"Last step: R{last.get('round')} {last.get('role')} — {last.get('summary', '')}")
    return "\n".join(lines)
