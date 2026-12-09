#!/usr/bin/env bash
# fb_engage_pass.sh — one scheduled Facebook engagement pass on the
# Galaxy S22+ via fb_phone_engage.py (phone-ADB lane, Meta
# mobile-apps-only rule). Scheduled passes are likes-only until comment
# generation is grounded in each post and passes the engagement voice gates.
#
# flock-guarded; safe for cron. Serial auto-detects like the IG/TikTok
# wrappers. Non-zero exits alert TG #ops deduped 20h.
#
# Env overrides: FB_SERIAL, FB_ENGAGE_LIKES/_DRY, FB_ENGAGE_MAX_SECONDS.
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
PY="${PYTHON:-$HOME/.venv-igreset/bin/python}"
REPO="$(cd "$HERE/../../../.." && pwd)"
LOG="${FB_ENGAGE_LOG:-$HOME/logs/fb-engage.log}"
LOCK="/tmp/fb-engage-pass.lock"
mkdir -p "$(dirname "$LOG")"

exec 9>"$LOCK"
flock -n 9 || { echo "$(date -Is) another pass running — skip" >>"$LOG"; exit 0; }

SERIAL="${FB_SERIAL:-}"
if [ -z "$SERIAL" ]; then
  SERIAL="$(adb devices 2>/dev/null | awk 'NR>1 && $2=="device" {print $1; exit}')"
fi
if [ -z "$SERIAL" ]; then
  echo "$(date -Is) no adb device online — skip" >>"$LOG"
  exit 0
fi

MAX="${FB_ENGAGE_MAX_SECONDS:-600}"
ARGS=(--serial "$SERIAL"
      --likes "${FB_ENGAGE_LIKES:-4}"
      --comments 0
      --max-seconds "$MAX")
[ "${FB_ENGAGE_DRY:-0}" = "1" ] && ARGS+=(--dry)

echo "$(date -Is) pass start serial=$SERIAL likes=${FB_ENGAGE_LIKES:-4} comments=0 dry=${FB_ENGAGE_DRY:-0}" >>"$LOG"
rc=0
timeout "$((MAX + 120))" "$PY" "$HERE/fb_phone_engage.py" "${ARGS[@]}" \
  >>"$LOG" 2>&1
rc=$?
echo "$(date -Is) pass end rc=$rc" >>"$LOG"

if [ "$rc" -ne 0 ] && [ "${FB_ENGAGE_DRY:-0}" != "1" ]; then
  STAMP="$HOME/logs/.fb-engage-alerted"
  now=$(date +%s)
  last=$(cat "$STAMP" 2>/dev/null || echo 0)
  if [ $((now - last)) -gt 72000 ]; then
    echo "$now" >"$STAMP"
    tail -5 "$LOG" | tr '\n' ' ' | cut -c1-400 > /tmp/fb-engage-alert.txt
    python3 "$REPO/.devin/skills/telegram-alert-ops/scripts/tg_alert.py" \
      ops "fb-engage pass failed rc=$rc serial=$SERIAL — $(cat /tmp/fb-engage-alert.txt)" \
      >>"$LOG" 2>&1 || true
  fi
fi
exit $rc
