#!/usr/bin/env bash
# memory_floor_watchdog.sh — tiered host memory governor.
# Cron every 5 min on the WSL host. The host (12 GB) runs ~45 containers +
# browsers at ~90% steady-state; when MemAvailable collapses, chromium
# renderers die mid-flow, the docker engine destabilizes, and CI runners
# flake. This governor sheds load in tiers before that cascade starts.
#
# Tiers (never touches production-critical lanes: social-api, workers,
# redis, postgres, n8n, linkedin sidecar, talk bridge, reverse proxies):
#   TIER1 (<1200 MB free): ollama, tiktok-browser-sidecar — inference +
#     deferrable engagement lane
#   TIER2 (<900 MB free): + messenger-sidecar, facebook-browser-sidecar —
#     engagement acts defer gracefully, sessions persist across restarts
#   RESTORE (>=2000 MB free): everything paused comes back up
#
# Install (WSL host cron):
#   */5 * * * * /home/tbaltzakis/cu130-slim/.devin/skills/linkedin-newsletter-ops/scripts/memory_floor_watchdog.sh >> /home/tbaltzakis/logs/memory_floor.log 2>&1
set -u
TIER1_MB=1200
TIER2_MB=900
RESTORE_MB=2000
TIER1_LANES="ollama tiktok-browser-sidecar"
TIER2_LANES="messenger-sidecar facebook-browser-sidecar"
STATE_FILE=/tmp/memory-floor-watchdog.paused

free_mb() { awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo; }
FREE=$(free_mb)

is_running() { docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$1"; }
is_paused()  { [ -s "$STATE_FILE" ] && grep -qx "$1" "$STATE_FILE"; }

pause_lane() {
  if is_running "$1" && ! is_paused "$1"; then
    docker stop "$1" >/dev/null 2>&1 && echo "$1" >> "$STATE_FILE" && echo "$(date -Is) paused $1 free=${FREE}MB"
  fi
}

if [ -s "$STATE_FILE" ]; then
  if [ "$FREE" -ge "$RESTORE_MB" ]; then
    while read -r lane; do
      [ -n "$lane" ] && docker start "$lane" >/dev/null 2>&1
    done < "$STATE_FILE"
    rm -f "$STATE_FILE"
    echo "$(date -Is) restored all lanes free=${FREE}MB"
    exit 0
  fi
  # Still below restore threshold — but check whether a deeper tier now applies
fi

if [ "$FREE" -lt "$TIER2_MB" ]; then
  for lane in $TIER1_LANES $TIER2_LANES; do pause_lane "$lane"; done
  echo "$(date -Is) TIER2 breach free=${FREE}MB"
elif [ "$FREE" -lt "$TIER1_MB" ]; then
  for lane in $TIER1_LANES; do pause_lane "$lane"; done
  echo "$(date -Is) TIER1 breach free=${FREE}MB"
fi
echo "$(date -Is) ok free=${FREE}MB"
exit 0
