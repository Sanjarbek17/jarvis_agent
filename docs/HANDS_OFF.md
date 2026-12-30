# Hands off when Sanjar touches the Mac (ticket 1f6f9959)

His rule: "if i touch my mac whatever it is it should stop controlling my mac".

**Root cause before this:** nothing that controlled the Mac ever looked at his real input. `scripts/mac.py` only noted its
own clicks (for the guard), and stopping a worker didn't reach its commands, because each leads its own process group.

## How it works
- `scripts/hands_watch.py`, one small process, listens to input (listen-only). macOS stamps an event with the pid of the
  program that made it; the real mouse, trackpad and keyboard have 0. It reads kind, movement and source, never keys.
- A *session* is one worker process, one Mac task or one remote control (`JARVIS_HANDS`, from `hands.env(owner)`).
- A real touch marks every session that has controlled the Mac as stopped, then kills its controlling commands. The
  worker lives on, may do work that needs no control, and reports why it stopped. It never resumes by itself.
- Tickets and the reel poster only start controlling after 60 s without a touch (Mac tasks: 5 s; he just asked for them).
- No watcher, no control: if it can't run or goes silent, every click is refused.
- State: `var/state/hands/` (`sessions/<session>/{began,stopped,pid.*}`), never synced between nodes.

## Every way to control the Mac
| Way | What stops it |
|---|---|
| `scripts/mac.py` (click, type, key, scroll, drag) | asks before every single event; releases held keys and buttons |
| Commands and loops around it, detached ones too | killed by session |
| `osascript`, `open` in a worker, a Mac task or `run_on_mac` | `scripts/hands_bin` in front of the real ones; full paths are blocked by the hook |
| `scripts/real_chrome.py` | opening refused, closing put off while he's there |
| Mac tasks (`mac_task`) | the whole task ends and says so |
| Remote control from his app or the website | refused until he opens the screen again (or 30 s without a touch) |
| A script posting its own events (Quartz) | recognised by its pid and killed |
| A visible browser driven by a script | found within 5 s by its remote-debugging switch, killed on touch |
| Reel poster and stats/comments check (haydovchi_darslari) | waits while he's there; a touch ends the run |

Not control, so not stopped: headless browsers (Instagram live stats, `post_reel.mjs`), screenshots, builds, one-off
instant actions he asks for (lock the screen, open a file in the editor).

## Limits
- While a password field has macOS's secure input on, key presses are hidden from every listener; mouse and trackpad are not.
- His own tools (Mac Hand Control, Freefall, the Codewalk pointer, the Claude app) aren't Jarvis's and aren't touched,
  unless a Jarvis worker started them.
