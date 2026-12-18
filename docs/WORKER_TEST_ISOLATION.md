# Worker Rule: Isolated Test Folder and Database

Every autonomous worker on **any project** must keep testing strictly isolated from live/production directories, containers, and databases.

## Core Rule

- **Never run tests, migrations, seeds, resets, or `docker compose` commands against a live/production database on any project.**
- **Never test directly inside a live `docker compose` directory.** When asked to test, verify, or spin up a service stack, work in a **separate isolated project folder** (e.g. a dedicated test copy, temp directory, or separate git worktree/checkout outside the live deployment directory).

## Required Isolation Checklist

Before running tests, database commands, or `docker compose`:

1. **Separate Project Directory**
   - Do not run test stacks, ad-hoc scripts, or `docker compose up` / `down` / `exec` / `run` inside the directory that owns the running live containers.
   - Use a separate test directory or isolated checkout/worktree, and keep any test `.env`, override files, and scratch artifacts inside that isolated directory (or `/tmp`).

2. **Separate Database & Runtime State**
   - Never connect tests to a live Postgres/MySQL/SQLite/Redis instance, live Docker volume, or live `var/` / `data/` directory.
   - Point test config (`DATABASE_URL`, `DB_HOST`, `DB_NAME`, SQLite path, `JARVIS_VAR`, etc.) strictly at an isolated test database/directory.
   - Use fresh fixtures or synthetic/test seed data only; never mutate, truncate, drop, or migrate live data.

3. **Isolated Docker Compose Stack (when Docker is used)**
   - Give the test stack its own Compose project name (`docker compose -p <project>-test-<ref>` or `COMPOSE_PROJECT_NAME=<project>-test-<ref>`) so Docker never collides with, stops, or recreates live containers, networks, or named volumes.
   - Use separate volume names/paths and non-conflicting host ports so live services remain untouched.
   - Never run `docker compose down -v` or `docker rm` against the live project name or live volumes.

4. **Use Project-Specific Isolation Helpers When Provided**
   - **Jarvis**: Tests must set `JARVIS_VAR` to a temporary directory (enforced by `core/paths.py` and `tests/conftest.py`) so tests never touch `<jarvis>/var/`.
   - **Theater**: Use `scripts/theater_preview.py start` (uses isolated preview containers, network, volumes, and Tailscale ports) instead of touching live production containers or ports.

5. **Clean Up Only Your Own Test Resources**
   - After verification passes, stop and remove only the isolated test containers, volumes, and temporary folders you created (e.g., `docker compose -p <project>-test-<ref> down -v`).
   - Never remove or restart live containers or another worker's worktree/stack.

## Where This Rule Is Enforced

- Standing rules injected into every worker, brain, and auto-answer prompt: `config/rules.md` (template: `config/rules.md.example`).
- Built-in worker prompt instructions: `core/config.py` (`TEST_ISOLATION_RULE`) and `core/runner.py` (`_worker_prompt`).
