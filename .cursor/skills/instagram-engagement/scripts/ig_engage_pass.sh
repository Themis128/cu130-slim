#!/usr/bin/env bash
# ig_engage_pass.sh — one scheduled Instagram engagement pass on the
# Galaxy S22+ via ig_phone_engage.py (phone-ADB lane, Meta
# mobile-apps-only rule). Companion to tiktok_engage_pass.sh.
#
# flock-guarded; safe for cron. Serial auto-detects like the TikTok
# wrapper. Non-zero exits alert TG #ops deduped 20h.
#
# Env overrides: IG_SERIAL, IG_ENGAGE_LIKES/_FOLLOW_BACKS/_DRY,
# IG_ENGAGE_MAX_SECONDS.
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
LOG="${IG_ENGAGE_LOG:-$HOME/logs/ig-engage.log}"
LOCK="/tmp/ig-engage-pass.lock"
mkdir -p "$(dirname "$LOG")"

exec 9>"$LOCK"
flock -n 9 || { echo "$(date -Is) another pass running — skip" >>"$LOG"; exit 0; }

SERIAL="${IG_SERIAL:-}"
if [ -z "$SERIAL" ]; then
  SERIAL="$(adb devices 2>/dev/null | awk 'NR>1 && $2=="device" {print $1; exit}')"
fi
if [ -z "$SERIAL" ]; then
  echo "$(date -Is) no adb device online — skip" >>"$LOG"
  exit 0
fi

MAX="${IG_ENGAGE_MAX_SECONDS:-420}"
ARGS=(--serial "$SERIAL"
      --likes "${IG_ENGAGE_LIKES:-4}"
      --follow-backs "${IG_ENGAGE_FOLLOW_BACKS:-2}"
      --max-seconds "$MAX")
[ "${IG_ENGAGE_DRY:-0}" = "1" ] && ARGS+=(--dry)

echo "$(date -Is) pass start serial=$SERIAL dry=${IG_ENGAGE_DRY:-0}" >>"$LOG"
rc=0
timeout "$((MAX + 120))" "$PY" "$HERE/ig_phone_engage.py" "${ARGS[@]}" \
  >>"$LOG" 2>&1
rc=$?
echo "$(date -Is) pass end rc=$rc" >>"$LOG"

# record this pass's acts into engagement_actions — brain visibility
RECORDER="$REPO/.devin/skills/engagement-ops/scripts/engagement_act_recorder.py"
if [ -f "$RECORDER" ] && [ "${IG_ENGAGE_DRY:-0}" != "1" ]; then
  awk '/pass start/{buf=""} {buf=buf $0 "\n"} END{printf "%s", buf}' "$LOG" 2>/dev/null \
    | python3 "$RECORDER" --platform instagram --lane ig-engage-pass 2>>"$LOG" || true
fi

if [ "$rc" -ne 0 ] && [ "${IG_ENGAGE_DRY:-0}" != "1" ]; then
  STAMP="$HOME/logs/.ig-engage-alerted"
  now=$(date +%s)
  last=$(cat "$STAMP" 2>/dev/null || echo 0)
  if [ $((now - last)) -gt 72000 ]; then
    echo "$now" >"$STAMP"
    tail -5 "$LOG" | tr '\n' ' ' | cut -c1-400 > /tmp/ig-engage-alert.txt
    python3 "$REPO/.devin/skills/telegram-alert-ops/scripts/tg_alert.py" \
      ops "ig-engage pass failed rc=$rc serial=$SERIAL — $(cat /tmp/ig-engage-alert.txt)" \
      >>"$LOG" 2>&1 || true
  fi
fi
exit $rc
