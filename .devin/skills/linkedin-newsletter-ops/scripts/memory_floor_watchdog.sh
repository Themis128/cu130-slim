#!/usr/bin/env bash
# memory_floor_watchdog.sh — self-regulating host memory watchdog.
# Cron every 5 min on the WSL host. Pauses heavy non-publish lanes when
# MemAvailable drops below FLOOR_MB; restarts them when memory recovers
# above RESTORE_MB. Continuous automation replacing the manual publish
# window gate — the newsletter publish path never again dies to renderer
# OOM kills.
#
# Install (WSL host cron):
#   */5 * * * * /home/tbaltzakis/cu130-slim/.devin/skills/linkedin-newsletter-ops/scripts/memory_floor_watchdog.sh >> /home/tbaltzakis/logs/memory_floor.log 2>&1
set -u
FLOOR_MB=1200
RESTORE_MB=2000
PAUSE_LANES="ollama tiktok-browser-sidecar"
STATE_FILE=/tmp/memory-floor-watchdog.paused

free_mb() { awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo; }
FREE=$(free_mb)

if [ -s "$STATE_FILE" ]; then
  if [ "$FREE" -ge "$RESTORE_MB" ]; then
    while read -r lane; do
      [ -n "$lane" ] && docker start "$lane" >/dev/null 2>&1
    done < "$STATE_FILE"
    rm -f "$STATE_FILE"
    echo "$(date -Is) restored lanes free=${FREE}MB"
  fi
  exit 0
fi

if [ "$FREE" -lt "$FLOOR_MB" ]; then
  : > "$STATE_FILE"
  for lane in $PAUSE_LANES; do
    if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$lane"; then
      docker stop "$lane" >/dev/null 2>&1 && echo "$lane" >> "$STATE_FILE"
    fi
  done
  echo "$(date -Is) floor breach free=${FREE}MB paused lanes"
fi
exit 0
