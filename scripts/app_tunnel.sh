#!/bin/sh
# Public HTTPS for the Jarvis phone app (ticket 31ed52a7 & 35e0990c): Cloudflare tunnel "jarvis-app",
# https://jarvis.sanjarbek17.uz (app API and website) -> the local app server on :8790.
# Runs on every cluster node (Mac, Andijon, Namangan), but ONLY stays connected while the
# local Jarvis :8790 is live so Cloudflare routes 100% of traffic to the active cluster node.
CONFIG="$HOME/.cloudflared/jarvis-app.yml"
CF="${CLOUDFLARED_BIN:-$(command -v cloudflared || echo /opt/homebrew/bin/cloudflared)}"

healthy() {
  curl -fsS --max-time 4 http://127.0.0.1:8790/api/health 2>/dev/null | grep -q '"login":true'
}

until healthy; do
  sleep 5
done

"$CF" tunnel --no-autoupdate --config "$CONFIG" run jarvis-app &
CF_PID=$!
trap 'kill "$CF_PID" 2>/dev/null || true' EXIT INT TERM

misses=0
while kill -0 "$CF_PID" 2>/dev/null; do
  if healthy; then
    misses=0
  else
    misses=$((misses + 1))
    if [ "$misses" -ge 2 ]; then
      kill "$CF_PID" 2>/dev/null || true
      wait "$CF_PID" 2>/dev/null || true
      exit 0
    fi
  fi
  sleep 5
done
wait "$CF_PID" 2>/dev/null || true
