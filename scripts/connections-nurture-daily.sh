#!/usr/bin/env bash
# connections-nurture-daily — paced LinkedIn connections nurture batch.
#
# Funnel B lane (funnel-strategies-2026-12-07): tier-tagged 1st-degree
# connections from the LinkedIn export, hot tier first. Mirrors
# newsletter-nurture-daily.sh exactly — same worker, same preflight, same
# idempotency contract (Lead New -> In Process per touch).
#
# Cron (user crontab): 45 8 * * *  /home/tbaltzakis/cu130-slim/scripts/connections-nurture-daily.sh
set -u

REPO="/home/tbaltzakis/cu130-slim"
LOG="/home/tbaltzakis/logs/connections-nurture.log"
LIMIT="${CONNECTIONS_NURTURE_LIMIT:-5}"
WORKER="${CONNECTIONS_NURTURE_WORKER:-social-worker-default}"

mkdir -p "$(dirname "$LOG")"
log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" | tee -a "$LOG"; }

for i in $(seq 1 18); do
  health="$(docker exec "$WORKER" python3 -c "
import urllib.request, json
try:
    print(urllib.request.urlopen('http://linkedin-browser-sidecar:9225/health', timeout=8).read().decode())
except Exception as e:
    print('{}')
" 2>/dev/null)"
  conn="$(printf '%s' "$health" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('browser_connected') and d.get('has_session') and not d.get('rate_limited'))" 2>/dev/null)"
  if [ "$conn" = "True" ]; then
    log "preflight ok (attempt $i)"
    break
  fi
  [ "$i" = "18" ] && { log "ABORT: sidecar not ready after 3min — skipping today"; exit 1; }
  sleep 10
done

log "run --approve --limit $LIMIT on $WORKER"
docker exec "$WORKER" python3 /app/scripts/connections_nurture.py run --approve --limit "$LIMIT" >>"$LOG" 2>&1
rc=$?
if [ $rc -eq 0 ]; then
  log "done rc=0"
else
  log "FAILED rc=$rc — see log above"
fi
exit $rc
