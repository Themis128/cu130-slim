#!/bin/bash
# WSL cutover master execution — phased with safety gates.
# Logs to /home/tbaltzakis/cutover.log — survives session drops.
LOG=/home/tbaltzakis/cutover.log
exec > >(tee -a "$LOG") 2>&1
echo "=== cutover-exec start $(date) ==="

WINPROJ=/mnt/c/Users/tbaltzakis/cu130-slim-deploy/deploy/socialauto-standalone

# --- Phase A: env2 + validation gates ---
echo "[A1] copying project env"
if [ ! -s "$WINPROJ/.env" ]; then
  cat /home/tbaltzakis/cu130-slim/deploy/socialauto-standalone/.env > "$WINPROJ/.env" 2>/dev/null
fi
SRC_SIZE=$(stat -c %s /home/tbaltzakis/cu130-slim/deploy/socialauto-standalone/.env 2>/dev/null || echo 0)
DST_SIZE=$(stat -c %s "$WINPROJ/.env" 2>/dev/null || echo 0)
echo "[A1] env2 src=$SRC_SIZE dst=$DST_SIZE"
if [ "$SRC_SIZE" -lt 100 ] || [ "$DST_SIZE" -lt 100 ]; then
  echo "[A1] GATE-FAIL: env2 missing or tiny — aborting before any recreate"
  exit 1
fi

echo "[A2] validating merged config on Windows tree"
cd "$WINPROJ" || { echo "[A2] GATE-FAIL: no windows project dir"; exit 1; }
WARN=$(docker.exe compose -f docker-compose.yml -f docker-compose.volume-migration.yml config 2>&1 >/dev/null | grep -c "is not set")
echo "[A2] unset-var warnings: $WARN"
if [ "$WARN" -gt 10 ]; then
  echo "[A2] GATE-FAIL: $WARN unset variables — env file not loading — aborting"
  exit 1
fi
CRIT=$(docker.exe compose -f docker-compose.yml -f docker-compose.volume-migration.yml config 2>/dev/null | grep -cE "SOCIAL_POSTGRES_PASSWORD=$|REDIS_PASSWORD=$")
echo "[A2] blank-critical count: $CRIT"
if [ "$CRIT" -gt 0 ]; then
  echo "[A2] GATE-FAIL: critical passwords would be blank — aborting"
  exit 1
fi

echo "[A3] verifying volume targets in merged config"
VOLCHECK=$(docker.exe compose -f docker-compose.yml -f docker-compose.volume-migration.yml config 2>/dev/null | grep -c "comfyui-models")
echo "[A3] comfyui-models refs: $VOLCHECK"
if [ "$VOLCHECK" -lt 1 ]; then
  echo "[A3] GATE-FAIL: volume mounts not in merged config — aborting"
  exit 1
fi
echo "[A] ALL GATES PASSED"

# --- Phase B: recreate from Windows tree ---
echo "[B1] compose up with migration override"
docker.exe compose -f docker-compose.yml -f docker-compose.volume-migration.yml up -d 2>&1 | tail -15
echo "[B1] up-rc=$?"

echo "[B2] settling 60s"
sleep 60

echo "[B3] health census"
docker ps --format "{{.Names}}|{{.State}}|{{.Status}}" 2>/dev/null | grep -E "^social-media-comfyui|^n8n\||^social-api\|" | head -5
echo "[B3] running=$(docker ps -q 2>/dev/null | wc -l) exited=$(docker ps -aq --filter status=exited 2>/dev/null | wc -l)"

echo "[B4] api probe"
docker exec social-api python3 -c "import urllib.request; print('api-health:', urllib.request.urlopen('http://localhost:8083/health', timeout=10).status)" 2>&1 | tail -1

echo "=== cutover-exec phase-B complete $(date) ==="
