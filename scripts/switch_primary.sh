#!/bin/sh
# Make Namangan the primary Jarvis node on all three machines (ticket 757ea014). Run ON THE MAC, from its jarvis
# folder, with the Mac's checkout already on the dev code that has core/maclink.py:
#
#   scripts/switch_primary.sh check                            # can it be done now? prints why not
#   scripts/switch_primary.sh check --allow-offline            # allow non-primary standbys to be offline
#   nohup scripts/switch_primary.sh apply >/dev/null 2>&1 &    # does it (starts after 90 s: let the caller finish)
#   nohup scripts/switch_primary.sh apply --allow-offline >/dev/null 2>&1 &
#
# Order matters. The Mac gets the new setting first (on disk only), then the servers get the new code and setting
# and their node agents restart: Namangan, now the primary, asks the Mac (still running Jarvis) to hand it back.
# The Mac hands over its state and stops; launchd starts it again with the new code and setting, and it waits as
# the standby that does the Mac-only jobs for Namangan (core/maclink.py). If the servers were switched while the Mac
# still thought it was the primary, the two would keep taking Jarvis from each other.
# Log: var/logs/switch_primary.log. PRIMARY=andijon scripts/switch_primary.sh ... picks another server.
set -u
cd "$(dirname "$0")/.." || exit 1
PRIMARY=${PRIMARY:-satira}
ALLOW_OFFLINE=${ALLOW_OFFLINE:-0}
for arg in "$@"; do
    [ "$arg" = "--allow-offline" ] && ALLOW_OFFLINE=1
done
LOG=var/logs/switch_primary.log
REMOTE=dev/side_project/projects/jarvis
SSH="ssh -o BatchMode=yes -o ConnectTimeout=8"
mkdir -p var/logs
log() { echo "$(date '+%F %T') $*" | tee -a "$LOG"; }

server_hosts() {
    .venv/bin/python -c '
import sys; sys.path.insert(0, ".")
from core import config
for h in config.remote_hosts():
    print(f"{h} {config.node_ssh_host(h)}")
' 2>/dev/null || printf 'andijon andijon\nnamangan namangan\n'
}

set_env() {   # the .env file here
    if grep -q '^JARVIS_PRIMARY=' "$1"; then
        sed -i.bak "s/^JARVIS_PRIMARY=.*/JARVIS_PRIMARY=$PRIMARY/" "$1" && rm -f "$1.bak"
    else
        printf '\nJARVIS_PRIMARY=%s\n' "$PRIMARY" >> "$1"
    fi
}

# on a server: dev code (fast-forward only, never over someone's work), the setting $1, its node agent restarted
remote_step() {
    printf '%s' 'set -e
cd '"$REMOTE"'
[ "$(git rev-parse --abbrev-ref HEAD)" = dev ] || { echo "checkout is on $(git rev-parse --abbrev-ref HEAD), not dev"; exit 3; }
[ -z "$(git status --porcelain --untracked-files=no)" ] || { echo "checkout has uncommitted changes"; exit 3; }
git fetch -q origin && git merge -q --ff-only origin/dev
[ -f core/maclink.py ] || { echo "dev has no core/maclink.py"; exit 3; }
if grep -q "^JARVIS_PRIMARY=" .env; then sed -i "s/^JARVIS_PRIMARY=.*/JARVIS_PRIMARY='"$1"'/" .env; else printf "\nJARVIS_PRIMARY='"$1"'\n" >> .env; fi
export XDG_RUNTIME_DIR=/run/user/$(id -u)
systemctl --user restart jarvis-node
echo "on $(git log --oneline -1)"'
}

check() {
    [ "$(uname)" = Darwin ] || { log "not on the Mac: run this on the Mac"; return 1; }
    [ -f core/maclink.py ] || { log "this checkout has no core/maclink.py yet: pull dev first"; return 1; }
    while read -r h ssh_h; do
        [ -z "$h" ] && continue
        if ! out=$($SSH "$ssh_h" "cd $REMOTE && git rev-parse --abbrev-ref HEAD && git status --porcelain --untracked-files=no | head -3" 2>&1); then
            if [ "$ALLOW_OFFLINE" = 1 ] && [ "$h" != "$PRIMARY" ]; then
                log "warning: standby $h is unreachable over ssh (skipped via --allow-offline)"
                continue
            fi
            log "$h can't be reached over ssh: $out"
            return 1
        fi
        [ "$(echo "$out" | head -1)" = dev ] || { log "$h's checkout is on $(echo "$out" | head -1), not dev"; return 1; }
        [ "$(echo "$out" | wc -l | tr -d ' ')" = 1 ] || { log "$h's checkout has uncommitted changes"; return 1; }
    done <<EOF
$(server_hosts)
EOF
    log "ready: the Mac and reachable server(s) can be switched to $PRIMARY"
}

apply() {
    sleep "${SWITCH_DELAY:-90}"
    check || exit 1
    set_env .env
    log "Mac: JARVIS_PRIMARY=$PRIMARY set (takes effect at its next start)"
    done_hosts="" fail="" offline=""
    while read -r h ssh_h; do
        [ -z "$h" ] && continue
        if out=$($SSH "$ssh_h" "$(remote_step "$PRIMARY")" 2>&1); then
            log "$h: updated and node agent restarted ($out)"
            done_hosts="$done_hosts $ssh_h"
        elif [ "$ALLOW_OFFLINE" = 1 ] && [ "$h" != "$PRIMARY" ]; then
            log "warning: standby $h unreachable, skipped ($out)"
            offline="$offline $h"
        else
            log "$h: FAILED: $out"
            fail="$fail $h"
        fi
    done <<EOF
$(server_hosts)
EOF
    if [ -n "$fail" ]; then
        # half-switched nodes would disagree on who is the primary (and one could start a second Jarvis): put every
        # node back on the Mac as the primary; the Mac keeps running Jarvis
        sed -i.bak "s/^JARVIS_PRIMARY=.*/JARVIS_PRIMARY=mac/" .env && rm -f .env.bak
        for h in $done_hosts; do
            $SSH "$h" "$(remote_step mac)" >/dev/null 2>&1 && log "$h: back to mac" || log "$h: COULDN'T PUT BACK to mac"
        done
        log "switch stopped (failed on:$fail); the Mac stays the primary"
        exit 1
    fi
    nohup scripts/restart_when_idle.sh >/dev/null 2>&1 &
    log "Mac: restart queued; $PRIMARY takes Jarvis back through its heartbeats"
    sleep 240
    state=$(.venv/bin/python - "$PRIMARY" <<'EOF'
import json, os, sys, urllib.request
sys.path.insert(0, ".")
from core import relay
env = relay._env()
url = relay.server_urls(env)[sys.argv[1]]
req = urllib.request.Request(f"{url}/cluster/status", headers={"Authorization": f"Bearer {env['JARVIS_CLUSTER_TOKEN']}"})
try:
    st = json.load(urllib.request.urlopen(req, timeout=15))
    print("running" if st.get("jarvis_running") else "not running")
except Exception as e:
    print(f"unreachable ({type(e).__name__})")
EOF
)
    log "after 4 min: Jarvis on $PRIMARY is $state"
    .venv/bin/python -c "
import sys; sys.path.insert(0, '.')
from core import outbox
outbox.send(text=sys.argv[1], wait=120)" "🔀 Primary switch: Jarvis on ${PRIMARY} is ${state}; the Mac is its standby and does the Mac-only jobs (log: ${LOG})." >/dev/null 2>&1
}

case "${1:-}" in
    check) check ;;
    apply) apply ;;
    *) sed -n '2,7p' "$0"; exit 2 ;;
esac
