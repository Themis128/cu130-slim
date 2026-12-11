#!/usr/bin/env bash
# threads_pwa_engage_pass.sh — one scheduled Threads engagement pass via
# the Windows 11 Threads PWA (threads_pwa_engage.py over UIA).
#
# LANE PRIORITY (owner directive 2026-12-10): the Win11 PWA is FIRST IN
# LINE for engagement acts; the Android phone lane (threads_phone_engage.py)
# is the secondary/fallback. This wrapper IS the expression of that rule:
# it runs the PWA pass first and only falls back to the phone lane when
# the PWA genuinely cannot act (no window — PC off/asleep, exit 2).
#
# flock-guarded; safe for cron. NOTE: UIA clicks move the real Windows
# cursor — keep to idle hours. Replies stay gated OFF by default until
# the reply-composer surface is verified in a supervised pass.
#
# Env overrides: THREADS_PWA_LIKES/_REPLIES/_FOLLOWS,
# THREADS_PWA_MAX_SECONDS, THREADS_PWA_DRY=1, THREADS_PWA_NO_FALLBACK=1.
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../../.." && pwd)"
PYW="/mnt/c/Program Files/Python312/pythonw.exe"
MCP_HIDE='C:\Users\tbaltzakis\devin-scripts\mcp-hide.pyw'
PS_EXE='C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
WIN_SCRIPT="${THREADS_PWA_SCRIPT:-C:\\Users\\tbaltzakis\\devin-scripts\\threads_pwa_engage.py}"
LOG="${THREADS_PWA_LOG:-$HOME/logs/threads-pwa-engage.log}"
LOCK="/tmp/threads-pwa-engage-pass.lock"
mkdir -p "$(dirname "$LOG")"

exec 9>"$LOCK"
flock -n 9 || { echo "$(date -Is) another pass running — skip" >>"$LOG"; exit 0; }

# niche query pool — mirrors THREADS_STRATEGY.md (Greek AI-for-business
# + ICP English automation queries)
QUERIES="AI automation for small business|small business IT costs|τεχνητή νοημοσύνη επιχειρήσεις|cloud cost optimization|αυτοματισμός επιχείρησης|AI agents for business|website hosting costs|digital transformation greece"
# reply texts stay EMPTY by default — reply-first is the strategy but
# genuine per-post text is required; the pool is only enabled once the
# reply-composer surface is verified in a supervised pass.
REPLIES="${THREADS_PWA_REPLY_TEXTS:-}"

MAX="${THREADS_PWA_MAX_SECONDS:-420}"
NREPLIES="${THREADS_PWA_REPLIES:-0}"
ARGS="--likes ${THREADS_PWA_LIKES:-4} --replies $NREPLIES --follows ${THREADS_PWA_FOLLOWS:-2} --searches \"$QUERIES\" --max-seconds $MAX"
# empty reply pool must OMIT the flag — the nested PowerShell quoting
# layer eats empty-string arguments (verified 2026-12-10: argparse
# "expected one argument" on --reply-texts "")
[ -n "$REPLIES" ] && ARGS="$ARGS --reply-texts \"$REPLIES\""
[ "${THREADS_PWA_DRY:-0}" = "1" ] && ARGS="$ARGS --dry"

echo "$(date -Is) pwa pass start dry=${THREADS_PWA_DRY:-0}" >>"$LOG"
rc=0
timeout "$((MAX + 180))" \
  "$PYW" "$MCP_HIDE" "$PS_EXE" -NoProfile -Command \
  "python $WIN_SCRIPT $ARGS" \
  >>"$LOG" 2>&1
rc=$?
echo "$(date -Is) pwa pass end rc=$rc" >>"$LOG"

# record this pass's acts into engagement_actions — the central brain
# can't steer what it can't see (audit 2026-12-12: threads acted daily
# but showed ZERO rows). awk prints the log slice since this pass's start.
RECORDER="$REPO/.devin/skills/engagement-ops/scripts/engagement_act_recorder.py"
if [ -f "$RECORDER" ] && [ "${THREADS_PWA_DRY:-0}" != "1" ]; then
  awk '/pwa pass start/{buf=""} {buf=buf $0 "\n"} END{printf "%s", buf}' "$LOG" 2>/dev/null \
    | python3 "$RECORDER" --platform threads --lane threads-pwa-engage 2>>"$LOG" || true
fi

# fallback: PWA unreachable (no window — PC off/asleep) → phone lane
if [ "$rc" = "2" ] && [ "${THREADS_PWA_NO_FALLBACK:-0}" != "1" ] \
   && [ "${THREADS_PWA_DRY:-0}" != "1" ]; then
  echo "$(date -Is) pwa unreachable — falling back to phone lane" >>"$LOG"
  bash "$HERE/threads_engage_pass.sh" >>"$LOG" 2>&1
  rc=$?
  echo "$(date -Is) phone fallback end rc=$rc" >>"$LOG"
fi

# alert on failure, deduped to one ops alert per 20h
if [ "$rc" -ne 0 ] && [ "${THREADS_PWA_DRY:-0}" != "1" ]; then
  STAMP="$HOME/logs/.threads-pwa-engage-alerted"
  now=$(date +%s)
  last=$(cat "$STAMP" 2>/dev/null || echo 0)
  if [ $((now - last)) -gt 72000 ]; then
    echo "$now" >"$STAMP"
    tail -5 "$LOG" | tr '\n' ' ' | cut -c1-400 > /tmp/th-pwa-engage-alert.txt
    python3 "$REPO/.devin/skills/telegram-alert-ops/scripts/tg_alert.py" \
      ops "threads-pwa-engage pass failed rc=$rc — $(cat /tmp/th-pwa-engage-alert.txt)" \
      >>"$LOG" 2>&1 || true
  fi
fi
exit $rc
