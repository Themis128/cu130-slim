#!/usr/bin/env bash
# newsletter_diag_fire.sh — the exact diagnostic-publish chain validated
# 2026-12-09: repair display → verify session → clear circuit → requeue →
# fire → watch for outcome. Each stage prints one line; non-zero exit means
# the publish cannot succeed and says why.
#
# Usage: newsletter_diag_fire.sh <issue-uuid> [--wait SECS]   (default wait 300)
set -u
ISSUE="${1:?usage: newsletter_diag_fire.sh <issue-uuid> [--wait SECS]}"
WAIT=300
[ "${2:-}" = "--wait" ] && WAIT="${3:-300}"

SIDECAR=dev-linkedin-browser-sidecar
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

echo "== stage 1: display =="
"$SCRIPT_DIR/xvfb_repair.sh" || exit 1

echo "== stage 2: session =="
SESS=$(docker exec "$SIDECAR" sh -c 'curl -s -m10 http://localhost:9225/health' 2>/dev/null)
echo "$SESS" | grep -q '"has_session":true' || {
  echo "session:dead — relogin needed (noVNC http://localhost:6090/vnc.html?autoconnect=1&resize=scale)"
  exit 1
}
echo "session:alive"

echo "== stage 3: memory gate =="
"$SCRIPT_DIR/publish_memory_gate.sh" open || echo "warn: floor miss, continuing (publish may crash mid-flow)"

echo "== stage 4: clear circuit + requeue =="
docker exec "$SIDECAR" sh -c 'curl -s -m8 -X POST http://localhost:9225/session/clear-rate-limit' >/dev/null 2>&1
docker exec social-postgres psql -U social_user -d social_automation -c \
  "UPDATE newsletter_issues SET status='queued', claimed_at=NULL, scheduled_for=NOW()-interval '1 minute' WHERE id='$ISSUE'" >/dev/null 2>&1
echo "requeued"

echo "== stage 5: fire =="
docker exec social-worker-default python -c \
  "from app.worker.celery_app import celery_app; celery_app.send_task('app.worker.tasks.newsletter_issues.dispatch_newsletter_issues')" >/dev/null 2>&1
echo "fired — watching up to ${WAIT}s"

deadline=$(( $(date +%s) + WAIT ))
last=""
while [ "$(date +%s)" -lt "$deadline" ]; do
  row=$(docker exec social-postgres psql -U social_user -d social_automation -t -A -c \
    "SELECT status, COALESCE(article_url,''), LEFT(COALESCE(last_error,''),460) FROM newsletter_issues WHERE id='$ISSUE'" 2>/dev/null | head -1)
  status=$(echo "$row" | cut -d'|' -f1)
  url=$(echo "$row" | cut -d'|' -f2)
  err=$(echo "$row" | cut -d'|' -f3)
  [ "$status" != "$last" ] && echo "status:$status" && last="$status"
  if [ -n "$url" ]; then
    echo "PUBLISHED: $url"
    "$SCRIPT_DIR/publish_memory_gate.sh" close >/dev/null 2>&1
    exit 0
  fi
  if [ "$status" = "failed" ]; then
    echo "FAILED: $err"
    # The step trace ([steps: a>b>c @ url]) pins the exact composer stage.
    "$SCRIPT_DIR/publish_memory_gate.sh" close >/dev/null 2>&1
    exit 1
  fi
  sleep 15
done
echo "timeout — still $last; check sidecar /debug/eval for live state"
"$SCRIPT_DIR/publish_memory_gate.sh" close >/dev/null 2>&1
exit 1
