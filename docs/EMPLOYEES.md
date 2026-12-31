# Employees (ticket 76a71d75)

Jarvis is the lead. It assigns tickets to **employees**, each with a fixed job, its own rules and a lasting memory,
instead of anonymous workers. Employees work across ALL projects.

## Staff
`config/employees.json`: `{id: {name, job, rules: [..]}}`. Edit it to hire, fire or retune. Starting staff: `designer`, `game-designer`, `artist-3d`, `japanese-teacher` (game work: Game Designer owns play, puzzles, kanji order and pacing; the Designer keeps menus, journal and other screens),
`builder` (shown as Programmer; "programmer" works as a name too), `builder-2` (Programmer 2), `tester`, `researcher`, `investigator` (analysis-only crash video reports with the crash-video-report skill, or one part of a big job; a whole crash scene is one job for the 3D Artist), `code-reviewer` (reviews code quality and file/folder structure of other employees' work, reports findings naming files, never edits; also reviews on its own, see core/autoreview.py and below). List: `scripts/employee.py list`.

## How work is shared (ticket 2960ab11)
A small job (one result one employee can finish in one ticket) goes to ONE employee, start to finish, as ONE ticket: no
separate analysis / build / fix tickets for different employees. A crash job is the same: the 3D Artist watches every
video, measures, builds and compares with the footage. Only big jobs are split (see Teams). Every job ends with one
check of the real result against Sanjar's request and done_when (the worker's `NOT DONE:` line, ticket f8241bf7); not
Done before it passes. There is no code refusing a crash ticket that covers video and scene. The text lives in
`core/employees.py:WORKING_WAY` (every employee's prompt), `core/brain.py` (the lead) and the `add_task` doc.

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
   {"id": "builder", "name": "Programmer", "job": "...", "state": "busy" | "idle",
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
Clean review or check: Sanjar gets no message. `VERDICT: PROBLEMS` bullets: a fix ticket for the Programmer is filed from
them; when it is Done with code, ONE check ticket is queued; the check ends the chain. Stopped projects, tickets without
code, tickets already reviewed and hand-assigned reviewer tickets queue nothing.

## Chain of command (ticket 5e6b4fcc)
Sanjar talks with the lead (Jarvis); the lead talks with the employees. An employee never messages Sanjar, because it
does not remember what he and the lead agreed. "Owner" in a rule always means the employee who owns a file in the team
plan. Every path from an employee to Sanjar, and what it does now:
- **Final `NEEDS ME:` question**: goes to the lead first (`runner._auto_answer`, `core/autoanswer.py`), for every
  employee ticket even when the project has `auto_answer: false`. The lead reads long-term memory, the ticket, project
  docs and rules, answers the employee and re-queues the ticket; Sanjar hears nothing. If it truly needs him, he gets
  the lead's own message with context (`autoanswer.lead_words`), once, never the employee's raw text.
- **Lead can't settle it** (auto-answer failed, or hit its per-ticket limit): same lead-worded message, not the raw text.
- **Permission questions** (main, deploys, payments, passwords/codes, anything irreversible, `autoanswer.PERMISSION`):
  always reach him in the lead's words, are never answered for him, and ignore the per-ticket limit.
- **"Waiting on you" at the end of a result without NEEDS ME** (`blocked_question`): same route as a question.
- **Done / Failed notices**: sent by the runner, i.e. by the lead, as the ticket's report. Unchanged. Clean automatic
  code reviews stay silent.
- **Files**: employees do not run `send_file.py`; they leave files in the ticket's screenshot folder and the lead forwards them.
- **Team messages** (`inbox/<emp>.md`): employee to employee only, never forwarded to Sanjar.
- **Selfcheck** (`core/selfcheck.py`): lists open "Needs me" tickets to the lead, who answers them first; only the lead messages him.
- **Work outside an employee's part**: a `HANDOFF: <what and why>` line in its final message. The runner files each as a
  queued ticket (no employee, so it is assigned by who fits) on the same board (`runner._file_handoffs`) and strips the lines from the report.
- **Decisions passed down**: an employee's prompt gets what long-term memory holds about the ticket
  ("what Sanjar and the lead already agreed", `autoanswer.decisions_for`).
Permissions stay Sanjar's: pushes to main, deploys of projects with real users (Theater, School, Obod Mahalla),
payments, passwords, deleting real data and anything irreversible need his explicit yes, asked by the lead. Deploys of
projects still in development are the lead's call (`config.project_deploy_allowed`): once tested they go live and the lead
then tells Sanjar. Employees take deploy questions to the lead, never to Sanjar.
