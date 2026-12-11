#!/usr/bin/env bash
# tiktok_pwa_engage_pass.sh — one scheduled TikTok engagement pass via
# the Windows 11 TikTok PWA (tt_pwa_engage.py over UIA/winps).
# Companion lane to tiktok_engage_pass.sh (phone-ADB) — use whichever
# surface is free; do NOT run both at the same time.
#
# Rotates the same niche query + comment pools. flock-guarded; safe
# for cron. NOTE: UIA clicks move the real Windows cursor — keep to
# idle hours.
#
# Env overrides: TIKTOK_PWA_LIKES/_COMMENTS/_FOLLOWS,
# TIKTOK_PWA_MAX_SECONDS, TIKTOK_PWA_DRY=1, TIKTOK_PWA_SCRIPT (deployed
# path on Windows).
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../../.." && pwd)"
# win-hidden.sh vars (winps itself is a bash function — `timeout` can't
# exec functions, so we call pythonw.exe + mcp-hide.pyw directly, the
# same hidden-console path winrun uses).
PYW="/mnt/c/Program Files/Python312/pythonw.exe"
MCP_HIDE='C:\Users\tbaltzakis\devin-scripts\mcp-hide.pyw'
PS_EXE='C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
WIN_SCRIPT="${TIKTOK_PWA_SCRIPT:-C:\\Users\\tbaltzakis\\devin-scripts\\tt_pwa_engage.py}"
LOG="${TIKTOK_PWA_LOG:-$HOME/logs/tiktok-pwa-engage.log}"
LOCK="/tmp/tiktok-pwa-engage-pass.lock"
mkdir -p "$(dirname "$LOG")"

exec 9>"$LOCK"
flock -n 9 || { echo "$(date -Is) another pass running — skip" >>"$LOG"; exit 0; }

QUERIES="τεχνητή νοημοσύνη|cloud computing|μικρομεσαίες επιχειρήσεις|επιχειρηματικότητα|digital marketing|cloud costs|startups|τεχνολογία"
COMMENTS="Πολύ χρήσιμο περιεχόμενο, ευχαριστώ!|Σωστή προσέγγιση, συνέχισε έτσι|Ενδιαφέρουσα οπτική, θα το δοκιμάσω|Μπράβο, πολύ καλή δουλειά|Πολύ καλή ανάλυση, συμφωνώ|Χρήσιμες πληροφορίες, αποθήκευσα|Ωραίο παράδειγμα, ευχαριστώ|Συμφωνώ απόλυτα, πολύ σωστά σημεία"

MAX="${TIKTOK_PWA_MAX_SECONDS:-420}"
ARGS="--likes ${TIKTOK_PWA_LIKES:-4} --comments ${TIKTOK_PWA_COMMENTS:-2} --follows ${TIKTOK_PWA_FOLLOWS:-2} --searches \"$QUERIES\" --comment-texts \"$COMMENTS\" --max-seconds $MAX"
[ "${TIKTOK_PWA_DRY:-0}" = "1" ] && ARGS="$ARGS --dry"

echo "$(date -Is) pass start dry=${TIKTOK_PWA_DRY:-0}" >>"$LOG"
rc=0
timeout "$((MAX + 180))" \
  "$PYW" "$MCP_HIDE" "$PS_EXE" -NoProfile -Command \
  "python $WIN_SCRIPT $ARGS" \
  >>"$LOG" 2>&1
rc=$?
echo "$(date -Is) pass end rc=$rc" >>"$LOG"

# record this pass's acts into engagement_actions — brain visibility
RECORDER="$REPO/.devin/skills/engagement-ops/scripts/engagement_act_recorder.py"
if [ -f "$RECORDER" ] && [ "${TIKTOK_PWA_DRY:-0}" != "1" ]; then
  awk '/pass start/{buf=""} {buf=buf $0 "\n"} END{printf "%s", buf}' "$LOG" 2>/dev/null \
    | python3 "$RECORDER" --platform tiktok --lane tiktok-pwa-engage 2>>"$LOG" || true
fi

# alert on failure, deduped to one ops alert per 20h
if [ "$rc" -ne 0 ] && [ "${TIKTOK_PWA_DRY:-0}" != "1" ]; then
  STAMP="$HOME/logs/.tiktok-pwa-engage-alerted"
  now=$(date +%s)
  last=$(cat "$STAMP" 2>/dev/null || echo 0)
  if [ $((now - last)) -gt 72000 ]; then
    echo "$now" >"$STAMP"
    tail -5 "$LOG" | tr '\n' ' ' | cut -c1-400 > /tmp/tt-pwa-engage-alert.txt
    python3 "$REPO/.devin/skills/telegram-alert-ops/scripts/tg_alert.py" \
      ops "tiktok-pwa-engage pass failed rc=$rc — $(cat /tmp/tt-pwa-engage-alert.txt)" \
      >>"$LOG" 2>&1 || true
  fi
fi
exit $rc
