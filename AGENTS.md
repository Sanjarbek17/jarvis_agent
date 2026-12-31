# AGENTS.md: Jarvis

Jarvis is Sanjar's autonomous personal assistant and developer companion. It runs 24/7 as a daemon
(macOS launchd; also systemd user services on servers such as Namangan). It takes calls and messages on Telegram
(@Jarvis_Sanjar), chat through a mobile app and a web portal, turns requests into tickets on project boards
(local SQLite, Notion, GitHub Issues) and dispatches Claude Code (`claude -p`) workers that implement and merge
on branches. Python 3.12+, uv, FastMCP. **CLAUDE.md has the worker notes** (restart procedure, git and test rules);
read it first. README.md is the long overview, `docs/JARVIS_PLAN.md` the design.

## Layout
- `jarvis.py`: entry point (Telegram listeners, daemon loop).
- `core/`: modules, e.g. `brain.py` (Claude sessions), `tools.py` (FastMCP tools), `voice.py` (speech/live TTS),
  `appserver.py` (REST + WebSocket, port 8790), `runner.py` (worker queue runner), `localboard.py`/`board.py`/`ghboard.py` (boards),
  `memory.py`/`coremem.py` (memory), `ramguard.py` (concurrency on an 8 GB Mac), `selfcheck.py`, `outbox.py`, `cluster.py`, `workerscope.py`.
- `scripts/`: CLI helpers (`board.py`, `send_file.py`, `send_message.py`, `real_chrome.py`, `heavy.py`, `host_service.py`,
  `restart_when_idle.sh`, `safe_restart_namangan.sh`, `node_agent.py`, ...).
- `config/`: `projects.json`, `nodes.json`, `rules.md` (standing rules, also put in every worker prompt); `*.example` files exist.
- `web/`: zero-build vanilla HTML/JS dashboard. `skills/`: `builder-critic-loop`, `i-have-adhd`, `public-domain`.
- `tests/`: pytest. `docs/`: JARVIS_PLAN.md, WORKER_TEST_ISOLATION.md. `demo/`, `assets/`.
- `var/`: runtime state, logs, locks, sessions (not source; `var/logs/jarvis.log`, `var/logs/restart.log`).

## Run / test (from README, CLAUDE.md, pyproject)
- Foreground for debugging: `uv run jarvis.py`. Logs: `tail -f var/logs/jarvis.log`.
- Tests: pytest (dev group, `pythonpath = ["."]`), e.g. `uv run pytest`. Never run tests or `docker compose` against a live DB or live project folder; use an isolated folder/worktree and test DB (docs/WORKER_TEST_ISOLATION.md).
- Boards: `uv run scripts/board.py list Jarvis`, `... show <ticket_id>`. Local-board projects ("local": true in projects.json) are read and changed with `scripts/board.py`, not Notion.
- Env var values live in `.env` (see `.env.example`); never print or commit them.

## Rules and gotchas
- Never restart Jarvis directly (`pkill -f jarvis.py`, `kill`, `launchctl kickstart -k`): it kills running workers and the caffeinate helper.
  Use `nohup scripts/restart_when_idle.sh >/dev/null 2>&1 &` (Mac) or `scripts/safe_restart_namangan.sh <ticket_ref> <worker_pid>` (Namangan), then finish the ticket.
  Edits to `jarvis.py` / `core/` go live only after a restart; `config/projects.json` reloads itself.
- Git: work on your own branch, merge into `dev` and push `dev`; never touch main unless the ticket explicitly allows it. Remove ticket worktrees and merged branches afterwards.
- Never judge a worker by pid alone (`core/procid.py`).
- Test tools via `core.tools.make_server(...).call_tool(...)`; test Notion changes on throwaway non-Queued cards, then archive them.
- Hosting: Tailscale address by default, no new subdomain unless Sanjar explicitly asks (`--public`); see `skills/public-domain/SKILL.md`.
- Ticket workers (including the Haydovchi darslari autopilot) run inside this system; commit messages cite the ticket id.
