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
#
# The restart that matters is the one on the node that runs Jarvis (the cluster's active holder, e.g. satira),
# not on the worker's own node: a ticket worker on Namangan restarted only Namangan's standby, so the real
# Jarvis kept its old code and model and "the safe restart never fired" (ticket 4935730a). When Jarvis isn't
# running here, the same restart is also scheduled on the holder over ssh (JARVIS_NO_FORWARD=1 turns that off).
# Only Namangan's key may log in to the other nodes, so from any other node ssh fails ("Host key verification failed"
# on andijon, ticket bbe9f11e): then the holder's node agent is asked over the nodes' own authenticated HTTPS link.
ROOT=$(cd "$(dirname "$0")/.." && pwd)
UNIT=${JARVIS_RESTART_UNIT:-jarvis-safe-restart.service}   # tests use their own unit
LOG="$ROOT/var/logs/restart.log"

# Ask this machine's own node agent who it is and who runs Jarvis, before the restart takes that agent down. Its name
# wins over JARVIS_NODE_NAME: that was set to satira by hand on namangan, so the script took namangan for the holder,
# never forwarded, and namangan's restart was reported as satira's (ticket 1064f390).
HEALTH=$(curl -s -m 5 "http://127.0.0.1:${JARVIS_NODE_PORT:-8780}/health" 2>/dev/null)
health_field() { printf '%s' "$HEALTH" | sed -n "s/.*\"$1\": *\"\([a-z0-9_-]*\)\".*/\1/p"; }
HOLDER=$(health_field active_holder)
ME=$(health_field node)
ASKED=$(printf '%s' "${JARVIS_NODE_NAME:-}" | tr 'A-Z' 'a-z')
if [ -n "$ME" ] && [ -n "$ASKED" ] && [ "$ASKED" != "$ME" ]; then
  echo "NOTE: this machine is $ME, not $ASKED: the restart here is $ME's" >&2
fi
ME=${ME:-${ASKED:-namangan}}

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

forward_to_holder() {
  [ -n "$JARVIS_NO_FORWARD" ] && return 0
  [ "$(systemctl --user is-active jarvis.service 2>/dev/null)" = "active" ] && return 0
  holder=$HOLDER
  case "$holder" in ''|"$ME") return 0 ;; esac
  echo "Jarvis runs on $holder, scheduling the safe restart there too:"
  # the worker belongs to this node, so the holder waits for its own work only (ref and pid 0),
  # while keeping the originating ticket ref in JARVIS_RESTART_TICKET so failures to update dev report there.
  ssh -o BatchMode=yes -o ConnectTimeout=10 "$holder" \
    "JARVIS_NODE_NAME=$holder JARVIS_NO_FORWARD=1 JARVIS_RESTART_TICKET=$FORWARD_TICKET sh \"\$HOME/dev/side_project/projects/jarvis/scripts/safe_restart_namangan.sh\" forwarded 0" \
    && return 0
  echo "no ssh to $holder from here, asking its node agent instead:"
  "$ROOT/.venv/bin/python" "$ROOT/scripts/ask_safe_restart.py" "$holder" ${FORWARD_TICKET:+"$FORWARD_TICKET"} \
    || echo "WARNING: could not schedule the restart on $holder" >&2
}

pos_idx=0
n_args=0
ticket_ref=""
for arg in "$@"; do
  if [ "$arg" != "--now-ish" ]; then
    pos_idx=$((pos_idx + 1))
    if [ "$pos_idx" -eq 1 ]; then
      ticket_ref=$arg
    elif [ "$pos_idx" -eq 2 ]; then
      arg=$(resolve_worker_pid "$arg")
    fi
  fi
  n_args=$((n_args + 1))
  eval "arg_$n_args=\$arg"
done

case "$ticket_ref" in
  ""|manual|forwarded|*[!A-Za-z0-9_-]*) FORWARD_TICKET="" ;;
  *) FORWARD_TICKET=$ticket_ref ;;
esac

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
  forward_to_holder
  exit 0
fi
systemctl --user reset-failed "$UNIT" >/dev/null 2>&1   # an old failed one, loaded before --collect

before=$(wc -l < "$LOG" 2>/dev/null || echo 0)
systemd-run --user --collect --quiet --unit="$UNIT" --working-directory="$ROOT" \
  --setenv=JARVIS_NODE_NAME="$ME" \
  --setenv=JARVIS_RESTART_DELAY="${JARVIS_RESTART_DELAY:-0}" \
  --setenv=JARVIS_RESTART_TICKET="${JARVIS_RESTART_TICKET:-}" \
  "$ROOT/.venv/bin/python" "$ROOT/scripts/restart_namangan.py" "$@" || {
  echo "ERROR: systemd-run could not start $UNIT" >&2; exit 1; }

sleep 2
if tail -n +"$((before + 1))" "$LOG" 2>/dev/null | grep -q "scheduled safe restart"; then
  echo "safe restart scheduled:"; tail -n +"$((before + 1))" "$LOG"
  forward_to_holder
  exit 0
fi
echo "ERROR: $UNIT started but wrote nothing to $LOG:" >&2
journalctl --user -u "$UNIT" -n 5 --no-pager -o cat >&2
exit 1
