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
PY="${PYTHON:-$HOME/.venv-igreset/bin/python}"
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
timeout "$(( ${TIKTOK_ENGAGE_MAX_SECONDS:-600} + 120 ))" \
  env PHONE_SERIAL="$SERIAL" "$PY" "$HERE/tiktok_phone_engage.py" "${ARGS[@]}" \
  >>"$LOG" 2>&1
rc=$?
echo "$(date -Is) pass end rc=$rc" >>"$LOG"
exit $rc
