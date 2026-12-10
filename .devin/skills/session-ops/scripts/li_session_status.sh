#!/usr/bin/env bash
# li_session_status.sh — one-shot LinkedIn sidecar session diagnostic.
# READ-ONLY: uses /health + docker inspect + rate-limit.json + watcher ps.
# NEVER calls /session or /login/* here — a logged-out navigate re-arms the
# 1h rate-limit circuit (verified 2026-12-10). For the decisive probe use
# li-session-verify2.sh pattern: wait for circuit clear + 10min quiet, ONE
# /session call, then stop.
set -u
SIDECAR=${SIDECAR_CONTAINER:-linkedin-browser-sidecar}

echo "=== linkedin-browser-sidecar ($SIDECAR) ==="
if docker ps --format '{{.Names}}' | grep -qx "$SIDECAR"; then
  docker inspect -f 'state={{.State.Status}} restarts={{.RestartCount}} started={{.State.StartedAt}}' "$SIDECAR" 2>/dev/null
else
  echo "CONTAINER NOT RUNNING"
  docker ps -a --format '{{.Names}} {{.Status}}' | grep -i linkedin || true
fi

echo
echo "=== /health (no navigate) ==="
curl -s -m 8 "http://localhost:9225/health" | python3 -c '
import json,sys
try:
    d=json.load(sys.stdin)
    for k in ("status","has_session","rate_limited","rate_limit_until","rate_limit_reason","browser_connected","page_ok","proxy"):
        print(f"  {k}={d.get(k)}")
except Exception as e:
    print(f"  /health unreachable: {e}")' 2>/dev/null || echo "  /health unreachable"

echo
echo "=== rate-limit.json (persisted in /data volume) ==="
docker exec "$SIDECAR" sh -c 'cat /data/rate-limit.json 2>/dev/null' | python3 -c '
import json,sys,time
try:
    d=json.load(sys.stdin)
    until=d.get("until",0)/1000 if d.get("until",0)>1e12 else d.get("until",0)
    now=time.time()
    print(f"  until={time.strftime(\"%Y-%m-%dT%H:%M:%SZ\", time.gmtime(until)) if until else \"none\"}")
    print(f"  reason={d.get(\"reason\")} expired={\"yes\" if until and until<now else \"no/armed\"}")
except Exception as e:
    print(f"  no rate-limit.json or parse fail: {e}")' 2>/dev/null || echo "  unreadable"

echo
echo "=== watchers ==="
ps aux | grep -E 'li-(device-approve|session-verify|session-heal|post-clearance|ingest-reenable|cookie-verify)' | grep -v grep | awk '{print "  pid="$2" "$11" "$12}' || true
[ -z "$(ps aux | grep -E 'li-(device|session|post|ingest|cookie)' | grep -v grep)" ] && echo "  (none running)"

echo
echo "=== recent logs ==="
for f in li-session-heal.log li-device-approve.log li-session-verify2.log li-post-clearance-verify.log; do
  if [ -f "$HOME/logs/$f" ]; then
    echo "  --- $f (tail) ---"
    tail -3 "$HOME/logs/$f" | sed 's/^/    /'
  fi
done

echo
echo "NOTE: has_session=true only means cookies exist — they may be dead."
echo "Decisive check = ONE /session probe AFTER rate_limited=false AND"
echo "browser_connected=true AND 10min quiet (see session-ops SKILL.md)."
