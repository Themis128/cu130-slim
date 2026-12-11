#!/usr/bin/env bash
# fb_engage_pass.sh — one scheduled Facebook engagement pass on the
# Galaxy S22+ via fb_phone_engage.py (phone-ADB lane, Meta
# mobile-apps-only rule).
#
# RE-ENABLED by owner directive 2026-12-12 ("we must add TikTok and
# Threads and FB to the equation") — superseding the 2026-12-09 revert
# (PR #3347 closed unmerged). The compliance constraint from that PR is
# preserved: the lane is strictly LIKES-ONLY (--comments 0); comments
# stay disabled until they are per-post grounded and pass the engagement
# voice gates.
#
# flock-guarded; safe for cron. Serial auto-detects like the IG wrapper.
# Non-zero exits alert TG #ops deduped 20h. Acts are recorded into
# engagement_actions via engagement_act_recorder.py so the central brain
# sees the lane.
#
# Env overrides: FB_SERIAL, FB_ENGAGE_LIKES/_DRY, FB_ENGAGE_MAX_SECONDS.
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

MAX="${FB_ENGAGE_MAX_SECONDS:-420}"
# likes-only — comments hard-disabled per the PR #3347 compliance design
ARGS=(--serial "$SERIAL"
      --likes "${FB_ENGAGE_LIKES:-4}"
      --comments 0
      --max-seconds "$MAX")
[ "${FB_ENGAGE_DRY:-0}" = "1" ] && ARGS+=(--dry)

echo "$(date -Is) pass start serial=$SERIAL dry=${FB_ENGAGE_DRY:-0}" >>"$LOG"
rc=0
timeout "$((MAX + 120))" "$PY" "$HERE/fb_phone_engage.py" "${ARGS[@]}" \
  >>"$LOG" 2>&1
rc=$?
echo "$(date -Is) pass end rc=$rc" >>"$LOG"

# record this pass's acts into engagement_actions — brain visibility
RECORDER="$REPO/.devin/skills/engagement-ops/scripts/engagement_act_recorder.py"
if [ -f "$RECORDER" ] && [ "${FB_ENGAGE_DRY:-0}" != "1" ]; then
  awk '/pass start/{buf=""} {buf=buf $0 "\n"} END{printf "%s", buf}' "$LOG" 2>/dev/null \
    | python3 "$RECORDER" --platform facebook --lane fb-engage-pass 2>>"$LOG" || true
fi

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
