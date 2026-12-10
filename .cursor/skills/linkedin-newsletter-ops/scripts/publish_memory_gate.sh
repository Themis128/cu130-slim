#!/usr/bin/env bash
# publish_memory_gate.sh — proactive memory reservation around a LinkedIn
# newsletter publish window. Host RAM is 12 GB at ~90% steady-state; chromium
# renderers die mid-flow (RemoteProtocolError / silent about:blank) when free
# memory drops below ~1 GB during the media-upload phase.
#
# Usage:
#   publish_memory_gate.sh open    — pause heavy lanes, verify floor, report MB free
#   publish_memory_gate.sh close   — restore the paused lanes
#   publish_memory_gate.sh status  — report free MB + lane states, no changes
#
# Exit 0 on `open` only when free memory >= FLOOR_MB after pausing.
set -u
FLOOR_MB=1500
# Heavy lanes that are safe to pause during a publish window (none serve the
# publish path). ollama ~1 GB RSS, tiktok sidecar ~400 MB.
PAUSE_LANES="ollama tiktok-browser-sidecar"
STATE_FILE=/tmp/publish-memory-gate.paused

free_mb() {
  docker exec social-postgres true >/dev/null 2>&1 # sanity: docker alive
  awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo
}

case "${1:-status}" in
  open)
    before=$(free_mb)
    : > "$STATE_FILE"
    for lane in $PAUSE_LANES; do
      if docker ps --format '{{.Names}}' | grep -qx "$lane"; then
        docker stop "$lane" >/dev/null 2>&1 && echo "$lane" >> "$STATE_FILE"
      fi
    done
    sleep 3
    after=$(free_mb)
    echo "memory-gate:open before=${before}MB after=${after}MB floor=${FLOOR_MB}MB"
    [ "$after" -ge "$FLOOR_MB" ] || { echo "memory-gate:floor-miss"; exit 1; }
    ;;
  close)
    if [ -f "$STATE_FILE" ]; then
      while read -r lane; do
        [ -n "$lane" ] && docker start "$lane" >/dev/null 2>&1
      done < "$STATE_FILE"
      rm -f "$STATE_FILE"
    fi
    echo "memory-gate:closed free=$(free_mb)MB"
    ;;
  status)
    echo "memory-gate:status free=$(free_mb)MB floor=${FLOOR_MB}MB"
    for lane in $PAUSE_LANES; do
      if docker ps --format '{{.Names}}' | grep -qx "$lane"; then
        echo "  $lane: running"
      else
        echo "  $lane: stopped"
      fi
    done
    ;;
  *)
    echo "usage: $0 open|close|status" >&2
    exit 2
    ;;
esac
