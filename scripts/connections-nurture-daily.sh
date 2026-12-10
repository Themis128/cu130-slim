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

# Single-instance guard: overlapping invocations (cron retry vs a manual
# run) must never double-send — the second one exits immediately.
exec 9>"/home/tbaltzakis/logs/.connections-nurture.flock"
flock -n 9 || { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) another instance running — exiting" >>"$LOG"; exit 0; }

# Same-day idempotency: a successful batch stamps this marker so midday
# retry invocations exit instead of double-sending. The per-lead status flip
# (New -> In Process) is the deep idempotency; this marker is the day-level one.
MARK="/home/tbaltzakis/logs/.connections-nurture.done-$(date -u +%F)"
if [ -e "$MARK" ]; then
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) already done today — skipping" >>"$LOG"
  exit 0
fi
ALERTED="/home/tbaltzakis/logs/.connections-nurture.alerted-$(date -u +%F)"
alert() {
  [ -e "$ALERTED" ] && return 0
  touch "$ALERTED"
  python3 "$REPO/.devin/skills/telegram-alert-ops/scripts/tg_alert.py" ops "connections-nurture: $1" >/dev/null 2>&1 || true
}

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
  log "preflight attempt $i/18: sidecar not ready"
  [ "$i" = "18" ] && { log "ABORT: sidecar not ready after 3min — skipping this slot"; alert "sidecar not ready after 3min preflight — batch skipped, retry lane will try again"; exit 1; }
  sleep 10
done

log "run --approve --limit $LIMIT on $WORKER"
docker exec "$WORKER" python3 /app/scripts/connections_nurture.py run --approve --limit "$LIMIT" >>"$LOG" 2>&1
rc=$?
if [ $rc -eq 0 ]; then
  log "done rc=0"
  touch "$MARK"
else
  log "FAILED rc=$rc — see log above"
  alert "batch FAILED rc=$rc — check ~/logs/connections-nurture.log"
fi
exit $rc
