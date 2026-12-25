---
name: builder-critic-loop
description: Run a Builder-Critic loop on any Jarvis project, where one worker builds and a separate fresh-context worker really tests and critiques it, repeating until a pass bar. Use when Sanjar asks for "one builds, another critiques", a "loop with a critic", or quality iteration on a game/app/feature.
---

# Builder-Critic loop (generic, any project)

One ticket = one worker, so a worker reviewing its own build is biased. This loop makes the
Builder and the Critic **separate board tickets** (fresh context each), chained with `--after`.
Code: `core/bcloop.py`, CLI `scripts/bc_loop.py`, Jarvis tool `builder_critic_loop`.

## Start (Jarvis or a worker)
Jarvis tool: `builder_critic_loop(action="start", project="Game", goal="...", test_plan="...", min_rounds=2, max_rounds=5)`
CLI: `.venv/bin/python scripts/bc_loop.py start --project Game --goal "..." --test-plan "..." [--slug x] [--host H] [--dimensions a,b,c] [--min-score 8 --min-average 8.5]`

- `goal`: what to build, concrete. `test_plan`: how the Critic must RUN/PLAY it (commands, two phones/two headless clients, URLs). A good test plan is what makes the critique real.
- Defaults: dimensions functionality, quality_polish, goal_fit, robustness, wow_factor; bar: each >= 8, average >= 8.5, 0 critical issues, round >= min_rounds (2). Hard cap 10 rounds.
- Several loops can run in one project (distinct `slug`).
- `status` / `stop` work the same way (stop unqueues/stops the loop's tickets).

## What each ticket does (the prompts already say it)
Builder R1: builds. Builder Rn: reads `.jarvis/bc-loops/<slug>/round-(n-1).md`, fixes root causes. Then
`record-builder`, commit, merge to `dev`, push, `queue-next`.
Critic: runs/plays the result, writes `.jarvis/bc-loops/<slug>/round-NN.md` (repro steps, severity), scores
each dimension, `record-critic` (a too-generous PASS is downgraded if the bar/min_rounds isn't met),
commit, push, `queue-next`. `queue-next` refuses if git isn't clean and pushed, or another ticket of the loop is open.
The loop ends on PASS or max_rounds; state is in `.jarvis/bc-loops/<slug>.json`.

## Rules
- The Critic never edits product code; the Builder never writes reviews.
- Builder, once a loop exists, do not start a second Builder in the same round; always go through `queue-next`.
- For a many-item job (e.g. several games), run one loop per item (one slug each).
