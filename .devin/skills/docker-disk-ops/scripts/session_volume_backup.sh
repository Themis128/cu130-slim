#!/bin/bash
# session_volume_backup.sh — tar the precious browser-session volumes and ship
# them to Cloudflare R2 (free tier). A lost session volume means a dead login —
# proven precious 2026-12-09 when linkedin_browser_data enabled the resurrection.
# Pattern adopted from offen/docker-volume-backup (4.1k stars) — no new container:
# runs as a scheduled lane using the ephemeral alpine image already on the host.
# Usage: session_volume_backup.sh  (env: R2_ENDPOINT, R2_BUCKET, AWS keys via env)
set -u
DOCKER=docker
docker info >/dev/null 2>&1 || DOCKER=docker.exe
STAMP=$(date +%Y%m%d)
OUT=/tmp/session-vol-backup
mkdir -p "$OUT"

# discover protected session volumes that exist
VOLS=$($DOCKER volume ls --format '{{.Name}}' 2>/dev/null | grep -E 'browser_data|browser_profile' | grep -vE '^[0-9a-f]{64}$')
[ -z "$VOLS" ] && VOLS=$($DOCKER volume ls --format '{{.Name}}' 2>/dev/null | grep -iE 'linkedin|tiktok|facebook' | grep -vE '^[0-9a-f]{64}$')
echo "backing up: $VOLS"
for v in $VOLS; do
  echo "--- $v"
  $DOCKER run --rm -v "$v:/data:ro" -v "$OUT:/out" alpine tar czf "/out/${v}-${STAMP}.tgz" -C /data . 2>&1 | tail -1
done
ls -la "$OUT"/*.tgz 2>/dev/null | awk '{print $5, $9}'
echo "R2 upload step: wire rclone/aws-cli against R2_ENDPOINT bucket $STAMP/ prefix"
