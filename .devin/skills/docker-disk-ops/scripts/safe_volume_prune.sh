#!/bin/bash
# safe_volume_prune.sh — delete ONLY junk orphaned volumes (hex-anonymous + dead
# buildx state). NEVER touches named volumes matching protected patterns:
# browser session data, DMR models, social/redis/n8n/monitoring data.
# Proven 2026-12-09: freed 24GB with zero data loss. Logged + idempotent.
set -u
DOCKER=docker
docker info >/dev/null 2>&1 || DOCKER=docker.exe
LOG=${1:-/tmp/safe-volume-prune.log}
echo "=== safe-volume-prune $(date) ===" >>"$LOG"

# volumes referenced by ANY container (running or stopped)
$DOCKER ps -a --format '{{.Names}}' 2>/dev/null | while read -r c; do
  $DOCKER inspect "$c" --format '{{range .Mounts}}{{.Name}}{{"\n"}}{{end}}' 2>/dev/null
done | sort -u | grep -v '^$' > /tmp/vol-ref.txt
$DOCKER volume ls --format '{{.Name}}' 2>/dev/null | sort -u > /tmp/vol-all.txt
comm -23 /tmp/vol-all.txt /tmp/vol-ref.txt > /tmp/vol-orphan.txt

DEL=0; KEPT=0
while read -r v; do
  [ -z "$v" ] && continue
  case "$v" in
    docker-model-runner-models|*browser_data*|*browser_profile*|*social*|*redis*|*n8n*|*prometheus*|*grafana*|*metrics*|*media*|*tunnel*|*linkedin*|*tiktok*|*comfyui*|*postgres*|*chroma*|*loki*)
      KEPT=$((KEPT+1)); continue;;
  esac
  if echo "$v" | grep -qE '^[0-9a-f]{64}$' || echo "$v" | grep -qE '^buildx_buildkit_builder-.*_state$'; then
    if $DOCKER volume rm "$v" >/dev/null 2>&1; then DEL=$((DEL+1)); fi
  else
    KEPT=$((KEPT+1))
  fi
done < /tmp/vol-orphan.txt
echo "deleted=$DEL kept-protected=$KEPT orphan-scan=$(wc -l < /tmp/vol-orphan.txt)" >>"$LOG"
tail -2 "$LOG"
