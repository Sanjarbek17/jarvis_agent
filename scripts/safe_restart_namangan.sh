#!/bin/sh
# Schedule Jarvis's safe restart on Namangan and check that it really is waiting (ticket 21aaab29).
#
#   scripts/safe_restart_namangan.sh <ticket_ref> <worker_pid> [--now-ish]
#
# Runs scripts/restart_namangan.py in its own transient systemd unit (so jarvis.service's
# KillMode=control-group doesn't kill it). Every path is absolute: `systemd-run --user` starts in
# $HOME, so the old relative command (`.venv/bin/python scripts/restart_namangan.py`) died at once
# with "can't open file /home/namangan/scripts/restart_namangan.py". The fix of ticket afbdc95d never
# went live that way and the limit kept flipping. --collect unloads a failed unit, so it can't block
# the next restart under the same unit name. Exits non-zero and says why if no restart is waiting.
ROOT=$(cd "$(dirname "$0")/.." && pwd)
UNIT=${JARVIS_RESTART_UNIT:-jarvis-safe-restart.service}   # tests use their own unit
LOG="$ROOT/var/logs/restart.log"

is_worker_pid() {
  [ -r "/proc/$1/cmdline" ] || return 1
  cmd=$(tr '\0' ' ' < "/proc/$1/cmdline" 2>/dev/null)
  exe=${cmd%% *}
  exe=${exe##*/}
  case "$exe" in
    agy|claude)
      case " $cmd " in
        *" --input-format "*) return 1 ;;   # Jarvis's own chat brain, not a ticket worker
        *" -p "*) return 0 ;;
      esac
      ;;
  esac
  return 1
}

resolve_worker_pid() {
  p=$1
  case "$p" in
    ''|*[!0-9]*) printf '%s\n' "$p"; return ;;
  esac
  [ -d "/proc/$p" ] || { printf '%s\n' "$p"; return; }
  if is_worker_pid "$p"; then
    printf '%s\n' "$p"
    return
  fi
  cur=$p
  hops=0
  while [ "$hops" -lt 16 ]; do
    ppid=$(ps -o ppid= -p "$cur" 2>/dev/null | tr -d ' ')
    case "$ppid" in
      ''|0|1|*[!0-9]*) break ;;
    esac
    if is_worker_pid "$ppid"; then
      printf '%s\n' "$ppid"
      return
    fi
    [ "$ppid" = "$cur" ] && break
    cur=$ppid
    hops=$((hops + 1))
  done
  printf '%s\n' "$p"
}

pos_idx=0
n_args=0
for arg in "$@"; do
  if [ "$arg" != "--now-ish" ]; then
    pos_idx=$((pos_idx + 1))
    if [ "$pos_idx" -eq 2 ]; then
      arg=$(resolve_worker_pid "$arg")
    fi
  fi
  n_args=$((n_args + 1))
  eval "arg_$n_args=\$arg"
done

if [ "$n_args" -gt 0 ]; then
  set --
  i=1
  while [ "$i" -le "$n_args" ]; do
    eval "val=\$arg_$i"
    set -- "$@" "$val"
    i=$((i + 1))
  done
fi

if [ "$(systemctl --user is-active "$UNIT" 2>/dev/null)" = "active" ]; then
  echo "a safe restart is already waiting ($UNIT); it will pick up the new code too"
  exit 0
fi
systemctl --user reset-failed "$UNIT" >/dev/null 2>&1   # an old failed one, loaded before --collect

before=$(wc -l < "$LOG" 2>/dev/null || echo 0)
systemd-run --user --collect --quiet --unit="$UNIT" --working-directory="$ROOT" \
  "$ROOT/.venv/bin/python" "$ROOT/scripts/restart_namangan.py" "$@" || {
  echo "ERROR: systemd-run could not start $UNIT" >&2; exit 1; }

sleep 2
if tail -n +"$((before + 1))" "$LOG" 2>/dev/null | grep -q "scheduled safe restart"; then
  echo "safe restart scheduled:"; tail -n +"$((before + 1))" "$LOG"
  exit 0
fi
echo "ERROR: $UNIT started but wrote nothing to $LOG:" >&2
journalctl --user -u "$UNIT" -n 5 --no-pager -o cat >&2
exit 1
