#!/usr/bin/env bash
# tiktok_engage_pass.sh — one scheduled TikTok engagement pass on the
# Galaxy S22+ via tiktok_phone_engage.py (phone-ADB lane).
#
# Rotates a niche query pool + a varied comment pool per run so passes
# don't look templated. flock-guarded; safe to run from cron.
#
# Env overrides: PHONE_SERIAL, TIKTOK_ENGAGE_LIKES/_COMMENTS/_FOLLOWS,
# TIKTOK_ENGAGE_MAX_SECONDS, TIKTOK_ENGAGE_DRY=1.
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
if [ -n "${PYTHON:-}" ]; then
  PY="$PYTHON"
elif [ -x "$HOME/.venv-igreset/bin/python" ]; then
  PY="$HOME/.venv-igreset/bin/python"
else
  PY="python3"
fi
LOG="${TIKTOK_ENGAGE_LOG:-$HOME/logs/tiktok-engage.log}"
LOCK="/tmp/tiktok-engage-pass.lock"
mkdir -p "$(dirname "$LOG")"

exec 9>"$LOCK"
flock -n 9 || { echo "$(date -Is) another pass running — skip" >>"$LOG"; exit 0; }

# Phone serial: env override, else first online adb device.
SERIAL="${PHONE_SERIAL:-}"
if [ -z "$SERIAL" ]; then
  SERIAL="$(adb devices 2>/dev/null | awk 'NR>1 && $2=="device" {print $1; exit}')"
fi
if [ -z "$SERIAL" ]; then
  echo "$(date -Is) no adb device online — skip" >>"$LOG"
  exit 0
fi

QUERIES="τεχνητή νοημοσύνη|cloud computing|μικρομεσαίες επιχειρήσεις|επιχειρηματικότητα|digital marketing|cloud costs|startups|τεχνολογία"
COMMENTS="Πολύ χρήσιμο περιεχόμενο, ευχαριστώ!|Σωστή προσέγγιση, συνέχισε έτσι|Ενδιαφέρουσα οπτική, θα το δοκιμάσω|Μπράβο, πολύ καλή δουλειά|Πολύ καλή ανάλυση, συμφωνώ|Χρήσιμες πληροφορίες, αποθήκευσα|Ωραίο παράδειγμα, ευχαριστώ|Συμφωνώ απόλυτα, πολύ σωστά σημεία"

ARGS=(--likes "${TIKTOK_ENGAGE_LIKES:-5}"
      --comments "${TIKTOK_ENGAGE_COMMENTS:-2}"
      --follows "${TIKTOK_ENGAGE_FOLLOWS:-2}"
      --searches "$QUERIES"
      --comment-texts "$COMMENTS"
      --max-seconds "${TIKTOK_ENGAGE_MAX_SECONDS:-600}")
[ "${TIKTOK_ENGAGE_DRY:-0}" = "1" ] && ARGS+=(--dry)

echo "$(date -Is) pass start serial=$SERIAL dry=${TIKTOK_ENGAGE_DRY:-0}" >>"$LOG"
rc=0
# rc=4 (search surface unreachable) is usually transient foreground theft
# by other phone crons — retry once after a pause. rc=3 (dead session)
# is a human gate, never retry.
for attempt in 1 2; do
  timeout "$(( ${TIKTOK_ENGAGE_MAX_SECONDS:-600} + 120 ))" \
    env PHONE_SERIAL="$SERIAL" "$PY" "$HERE/tiktok_phone_engage.py" "${ARGS[@]}" \
    >>"$LOG" 2>&1
  rc=$?
  [ "$rc" -ne 4 ] && break
  [ "$attempt" -eq 1 ] && { echo "$(date -Is) rc=4 — retrying in 90s" >>"$LOG"; sleep 90; }
done
echo "$(date -Is) pass end rc=$rc" >>"$LOG"

# record this pass's acts into engagement_actions — brain visibility
RECORDER="$REPO/.devin/skills/engagement-ops/scripts/engagement_act_recorder.py"
if [ -f "$RECORDER" ] && [ "${TIKTOK_ENGAGE_DRY:-0}" != "1" ]; then
  awk '/pass start/{buf=""} {buf=buf $0 "\n"} END{printf "%s", buf}' "$LOG" 2>/dev/null \
    | python3 "$RECORDER" --platform tiktok --lane tiktok-engage-pass 2>>"$LOG" || true
fi

# alert on failure, deduped to one ops alert per 20h
if [ "$rc" -ne 0 ] && [ "${TIKTOK_ENGAGE_DRY:-0}" != "1" ]; then
  STAMP="$HOME/logs/.tiktok-engage-alerted"
  now=$(date +%s)
  last=$(cat "$STAMP" 2>/dev/null || echo 0)
  if [ $((now - last)) -gt 72000 ]; then
    echo "$now" >"$STAMP"
    tail -5 "$LOG" | tr '\n' ' ' | cut -c1-400 > /tmp/tt-engage-alert.txt
    python3 "$HOME/cu130-slim/.devin/skills/telegram-alert-ops/scripts/tg_alert.py" \
      ops "tiktok-engage pass failed rc=$rc serial=$SERIAL — $(cat /tmp/tt-engage-alert.txt)" \
      >>"$LOG" 2>&1 || true
  fi
fi
exit $rc
