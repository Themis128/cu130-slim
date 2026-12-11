#!/usr/bin/env bash
# threads_engage_pass.sh — one scheduled Threads engagement pass on the
# Galaxy S22+ via threads_phone_engage.py (phone-ADB lane, Meta
# mobile-apps-only rule). Companion to tiktok_engage_pass.sh.
#
# flock-guarded; safe for cron. Serial auto-detects like the TikTok
# wrapper. Non-zero exits alert TG #ops deduped 20h.
#
# Env overrides: THREADS_SERIAL, THREADS_ENGAGE_LIKES/_REPLIES/_DRY,
# THREADS_ENGAGE_MAX_SECONDS.
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
if [ -n "${PYTHON:-}" ]; then
  PY="$PYTHON"
elif [ -x "$HOME/.venv-igreset/bin/python" ]; then
  PY="$HOME/.venv-igreset/bin/python"
else
  PY="python3"
fi
REPO="$(cd "$HERE/../../../.." && pwd)"
LOG="${THREADS_ENGAGE_LOG:-$HOME/logs/threads-engage.log}"
LOCK="/tmp/threads-engage-pass.lock"
mkdir -p "$(dirname "$LOG")"

exec 9>"$LOCK"
flock -n 9 || { echo "$(date -Is) another pass running — skip" >>"$LOG"; exit 0; }

SERIAL="${THREADS_SERIAL:-}"
if [ -z "$SERIAL" ]; then
  SERIAL="$(adb devices 2>/dev/null | awk 'NR>1 && $2=="device" {print $1; exit}')"
fi
if [ -z "$SERIAL" ]; then
  echo "$(date -Is) no adb device online — skip" >>"$LOG"
  exit 0
fi

MAX="${THREADS_ENGAGE_MAX_SECONDS:-420}"
ARGS=(--serial "$SERIAL"
      --likes "${THREADS_ENGAGE_LIKES:-4}"
      --replies "${THREADS_ENGAGE_REPLIES:-1}"
      --max-seconds "$MAX")
[ "${THREADS_ENGAGE_DRY:-0}" = "1" ] && ARGS+=(--dry)

echo "$(date -Is) pass start serial=$SERIAL dry=${THREADS_ENGAGE_DRY:-0}" >>"$LOG"
rc=0
timeout "$((MAX + 120))" "$PY" "$HERE/threads_phone_engage.py" "${ARGS[@]}" \
  >>"$LOG" 2>&1
rc=$?
echo "$(date -Is) pass end rc=$rc" >>"$LOG"

# record this pass's acts into engagement_actions — brain visibility
RECORDER="$REPO/.devin/skills/engagement-ops/scripts/engagement_act_recorder.py"
if [ -f "$RECORDER" ] && [ "${THREADS_ENGAGE_DRY:-0}" != "1" ]; then
  awk '/pass start/{buf=""} {buf=buf $0 "\n"} END{printf "%s", buf}' "$LOG" 2>/dev/null \
    | python3 "$RECORDER" --platform threads --lane threads-engage-pass 2>>"$LOG" || true
fi

if [ "$rc" -ne 0 ] && [ "${THREADS_ENGAGE_DRY:-0}" != "1" ]; then
  STAMP="$HOME/logs/.threads-engage-alerted"
  now=$(date +%s)
  last=$(cat "$STAMP" 2>/dev/null || echo 0)
  if [ $((now - last)) -gt 72000 ]; then
    echo "$now" >"$STAMP"
    tail -5 "$LOG" | tr '\n' ' ' | cut -c1-400 > /tmp/threads-engage-alert.txt
    python3 "$REPO/.devin/skills/telegram-alert-ops/scripts/tg_alert.py" \
      ops "threads-engage pass failed rc=$rc serial=$SERIAL — $(cat /tmp/threads-engage-alert.txt)" \
      >>"$LOG" 2>&1 || true
  fi
fi
exit $rc
