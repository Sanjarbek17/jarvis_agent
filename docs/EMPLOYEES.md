# Employees (ticket 76a71d75)

Jarvis is the lead. It assigns tickets to **employees**, each with a fixed job, its own rules and a lasting memory,
instead of anonymous workers. Employees work across ALL projects.

## Staff
`config/employees.json`: `{id: {name, job, rules: [..]}}`. Edit it to hire, fire or retune. Starting staff: `designer`, `game-designer`, `artist-3d`, `japanese-teacher` (game work: Game Designer owns play, puzzles, kanji order and pacing; the Designer keeps menus, journal and other screens),
`builder`, `builder-2`, `tester`, `researcher`, `code-reviewer` (reviews code quality and file/folder structure of other employees' work, reports findings naming files, never edits; also reviews on its own, see core/autoreview.py and below). List: `scripts/employee.py list`.

## Assigning
- `scripts/board.py add <project> <title> --employee builder --queue`, `board.py edit <ref> --employee tester` (`""` clears).
- Brain tools: `add_task(..., employee="builder")`, `queue_ticket(..., employee="tester")`.
- Boards on the Mac (local boards) only. A ticket with no employee runs exactly as before.
- The runner puts the employee's job, rules and memory into the worker prompt (`core/employees.py:prompt_block`).

## Memory
- `<var>/employees/<id>/general.md`: lessons that hold everywhere (Sanjar's taste).
- `<var>/employees/<id>/projects/<project>.md`: that project's details, loaded ONLY for a run on that project.
- Workers save with `scripts/employee.py remember <id> --general "..."` or `--project <P> "..."`.

## Teams (several employees, one piece of work): `core/teamwork.py`, `scripts/team.py`
Small fixes go to one employee; tightly connected work is not split. Otherwise `team.py launch` files one ticket
per employee. Shared state is in `<var>/teams/<slug>/`: `plan.md` (the one written plan), `owners.json` (file
ownership, claims can't overlap), `decisions.md` (all shared decisions), `inbox/<emp>.md` (direct messages, only
when blocked). Each employee works on branch `team-<slug>/<emp>`. The **integrator** (its ticket waits for all
others via `after`) runs `team.py join`, which refuses a branch that touched files it doesn't own, merges all parts
into `join-<slug>`, verifies no part was overwritten, then tests the whole. The Tester ticket afterwards is the
Critic of the builder-critic loop (`core/bcloop.py`) and can reject the result.

## App server: `GET /api/employees` (login required, same auth as `/api/workers`)
```
{"employees": [
   {"id": "builder", "name": "Builder", "job": "...", "state": "busy" | "idle",
    "project": "Jarvis", "ticket": "76a71d75", "title": "plain ticket title",
    "step": "raw current step", "plain_step": "Editing Api.kt", "started": 1767000000.0,
    "host": "namangan", "also": ["ref2"]}      // project..host are "" / 0 when idle; `also` only when busy
 ],
 "busy": 1, "idle": 4, "at": 1767000100.0, "node": "namangan"}
```
One row per employee on the staff, in `config/employees.json` order. An employee on several tickets shows the
oldest; the rest are in `also`. `/api/workers` rows also carry `employee` ("" for anonymous workers).

## Automatic code review (ticket c015af84)

`core/autoreview.py`: after a ticket is Done and its result sent to Sanjar, if its commits (found by the ticket ref in
`git log --grep`) changed code files, one review ticket is queued for the Code Reviewer on the same board. A project's
first review also covers its whole folder structure (once per project, `structure_done` in `var/state/autoreview.json`).
Clean review or check: Sanjar gets no message. `VERDICT: PROBLEMS` bullets: a fix ticket for the Builder is filed from
them; when it is Done with code, ONE check ticket is queued; the check ends the chain. Stopped projects, tickets without
code, tickets already reviewed and hand-assigned reviewer tickets queue nothing.
