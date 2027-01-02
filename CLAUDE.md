# Jarvis — notes for workers on Jarvis tickets

You run *inside* Jarvis: Jarvis started you as a ticket worker. Overview in README.md.

## Restarting Jarvis ("restart yourself" tickets)

Code changes to jarvis.py / core/ only go live after a restart. Never restart it directly
(`pkill -f jarvis.py`, `kill <pid>`, `launchctl kickstart -k`): that kills you and every other
running worker mid-ticket, and `pkill -f jarvis.py` also hits the caffeinate helper.

Instead start the waiting restart and finish your ticket:

On the Mac (launchd):

    nohup scripts/restart_when_idle.sh >/dev/null 2>&1 &            # waits for active calls or chat answers
    nohup scripts/restart_when_idle.sh --now-ish >/dev/null 2>&1 &  # drops active calls too

On Namangan (systemd user services):

    scripts/safe_restart_namangan.sh <ticket_ref> <worker_pid>

It starts `scripts/restart_namangan.py` in its own transient unit (so `KillMode=control-group` doesn't
kill it) and exits non-zero if no restart is waiting. Don't call `systemd-run` by hand with relative
paths: `systemd-run --user` starts in $HOME, the script isn't found, and the restart silently never
happens (ticket afbdc95d's fix stayed offline that way, ticket 21aaab29). Only report "restart queued"
if the wrapper printed "safe restart scheduled".
From a standby node it also schedules the restart on the node that runs Jarvis: over SSH, or through that node's agent
(`/cluster/safe_restart`) where SSH isn't allowed; only Namangan's key may log in to the other nodes (ticket bbe9f11e).

It restarts Jarvis safely without waiting for running ticket workers on the Mac (they run detached and
are adopted by the new instance). On the servers workers run in their own systemd scope (core/workerscope.py), so a
restart neither waits for them nor kills them; it waits for active calls, active chat answers and any worker still
inside the `jarvis.service` / `jarvis-node.service` cgroup, then restarts `jarvis-node.service` and `jarvis.service`
(resolving a subshell PID like `$$` to the enclosing worker PID).
`remote_workers.json` lists the workers a node's agent started: the runner tells the node to drop an entry (owed calls wait
in `forget_workers.json` until the node answers), and the node itself drops one whose worker has been gone for a day. Never
judge a worker by its pid alone: `core/procid.py` tells it from a later process with the same pid (ticket ce881bd7).
A restart ticket stays "Waiting" (not Done) until the restart really happened: the script records its outcome in
`var/state/restart_tickets.json` and the runner then marks the ticket Done, or Failed if the restart gave up or died
(ticket 68ca829b). Only one can wait at a time (a second one exits). Check `var/logs/restart.log`.

Not needed after editing config/projects.json: Jarvis reloads that by itself.

## Other rules
- Standing rules from Sanjar are in config/rules.md (also put into every worker's prompt).
- Isolated tests & DBs: never run tests or `docker compose` against a live DB or inside a live `docker compose` directory on any project; use an isolated folder/worktree and test DB ([docs/WORKER_TEST_ISOLATION.md](docs/WORKER_TEST_ISOLATION.md)).
- Git: work on your own branch, then merge it into `dev` and push `dev` yourself (no asking).
  Never touch main unless this ticket was explicitly allowed to; Sanjar tests `dev`, then has it
  merged to main in one go. If you made a worktree for the ticket, remove it after the merge to
  `dev` (from the main checkout) and delete the merged branch.
- Boards on the Mac ("local": true in projects.json) are read and changed with `scripts/board.py`, not Notion.
- Anything that controls the Mac (pointer, keys, windows, his Chrome) goes through `core/hands/`: Sanjar's own touch stops
  it at once, for good. New launcher: `env=hands.env(owner)`; new control code: `hands.begin()`, then `hands.check()` before
  every action. See [docs/HANDS_OFF.md](docs/HANDS_OFF.md) (ticket 1f6f9959).
- Test tools through `core.tools.make_server(...).call_tool(...)`; test Notion changes on
  throwaway cards that are never "Queued" (the live runner would pick them up), then archive them.
- Hosting a service or preview: `host_service.py start` gives a Tailscale URL (`http://<tailscale-ip>:<port>`) and creates
  NO subdomain (Sanjar's rule, ticket 234983b5); `--public` (a `<name>.sanjarbek17.uz` link) only when he explicitly asked.
  Follow `skills/public-domain/SKILL.md`; never give a link before opening it (`host_service.py` health checks it).
- Sanjar's blog @sanjarbek1718 (project "Blog", `core/blog.py`, ticket c558983c): he and Jarvis debate each idea first, a draft is
  accepted only on an idea he agreed to (`blog_idea`, ticket 20a5043f); both go in with `scripts/blog.py`, and only
  `blog_decide` on his own OK posts. Never post to the channel any other way, not even as a test.
