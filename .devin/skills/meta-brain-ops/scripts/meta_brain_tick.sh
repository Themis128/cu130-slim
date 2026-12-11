#!/usr/bin/env bash
# meta_brain_tick.sh — spawn the META-BRAIN orchestrator tick: a headless
# Devin session that reads the serena-memory ledger, triages outstanding
# work, delegates to subagents/skill lanes, writes findings back, and
# escalates human gates to Telegram. Cron-dropped every 2h.
#
# Pattern cloned from pr-agent-sweep.sh (proven lane-A plumbing):
# lock-serialized, positive-auth evidence check, quota circuit breaker.
#
# CROSS-LANE COHERENCE (2026-12-11): the WSL cron lane and the Windows
# schtasks lane are BOTH armed as mutual backup (WSL egress blackholes heal
# and recur). They must never run two brains at once — lock+state live on
# the SHARED Windows filesystem (/mnt/c == C:\) inside a mkdir-atomic
# per-slot claim dir, the only primitive coherent across drvfs + NTFS.
# Whichever lane fires first owns the slot; the other skips. The claim
# intentionally persists for the whole 2h slot even after a fast IDLE tick,
# so the backup lane never reruns the same tick two minutes later.
set -u
export PATH="/usr/local/bin:/usr/bin:/bin:$HOME/.local/bin:$PATH"
STATE="/mnt/c/Users/tbaltzakis/.local/state/meta-brain"
LOG="$STATE/meta-brain-tick.log"
mkdir -p "$HOME/logs"

# fall back to a WSL-local log line when the shared state dir is unreachable
if ! mkdir -p "$STATE" 2>/dev/null || [ ! -w "$STATE" ]; then
  echo "$(date -u +%FT%TZ) shared state $STATE unreachable — skip (windows lane covers)" >>"$HOME/logs/meta-brain-tick.log"
  exit 0
fi
exec >>"$LOG" 2>&1

echo "$(date -u +%FT%TZ) --- tick start (wsl lane) ---"

# --- cross-lane slot claim ---------------------------------------------------
# One brain per 2h UTC slot across BOTH schedulers. mkdir is the atomic
# cross-platform lock primitive on the shared state dir.
slot=$(( $(date -u +%s) / 7200 ))
CLAIM="$STATE/cross-lane-claim-$slot"
if ! mkdir "$CLAIM" 2>/dev/null; then
  echo "$(date -u +%FT%TZ) cross-lane claim exists for slot $slot — skip"
  exit 0
fi
echo "$$ $(date +%s) wsl" >"$CLAIM/owner" 2>/dev/null || true
# prune claims from previous slots opportunistically
for old in "$STATE"/cross-lane-claim-*; do
  [ -d "$old" ] || continue
  case "$old" in *"cross-lane-claim-$slot") continue ;; esac
  rm -rf "$old" 2>/dev/null || true
done

# The claim persists once a brain was actually SPAWNED (KEEP_CLAIM=1), so the
# backup lane cannot rerun the slot. Lane-local pre-spawn aborts release it —
# a dead lane must not block the healthy backup lane.
KEEP_CLAIM=0
release_claim() { [ "$KEEP_CLAIM" = 0 ] && rm -rf "$CLAIM" 2>/dev/null || true; }
trap release_claim EXIT

# --- quota circuit breaker ---------------------------------------------------
# If a recent tick hit out_of_quota, back off for 12h (file mtime is the
# backoff start). ACUs are a cost surface per owner directive.
BACKOFF="$STATE/quota-backoff"
if [ -f "$BACKOFF" ]; then
  age=$(( $(date +%s) - $(stat -c %Y "$BACKOFF") ))
  if [ "$age" -lt 43200 ]; then
    echo "$(date -u +%FT%TZ) quota backoff active ($(( (43200-age)/60 ))min left) — skip"
    exit 0
  fi
  rm -f "$BACKOFF"
fi

# --- resolve the devin binary (newest .devin-server hash wins) --------------
DEVIN_BIN="${DEVIN_BIN:-}"
if [ -z "$DEVIN_BIN" ]; then
  for cand in "$(command -v devin 2>/dev/null)" \
              "$HOME/.local/bin/devin" \
              $(ls -t "$HOME"/.devin-server/bin/*/extensions/windsurf/devin/bin/devin 2>/dev/null) \
              $(ls -t "$HOME"/.devin-server/bin/*/bin/remote-cli/devin-desktop 2>/dev/null); do
    [ -n "$cand" ] && [ -x "$cand" ] && DEVIN_BIN="$cand" && break
  done
fi
if [ -z "$DEVIN_BIN" ]; then
  echo "$(date -u +%FT%TZ) FATAL: devin binary not found"
  exit 1
fi

# positive auth evidence: output non-empty and lacking "not logged in"
auth_out=$(timeout 40 "$DEVIN_BIN" auth status 2>&1)
if [ -z "$auth_out" ] || echo "$auth_out" | grep -qi "not logged in"; then
  echo "$(date -u +%FT%TZ) devin not logged in — tick aborted (no fallback lane; the brain IS the agent)"
  exit 1
fi

PROMPT_FILE="$HOME/scripts/meta_brain_tick.prompt.md"
[ -f "$PROMPT_FILE" ] || PROMPT_FILE="$HOME/cu130-slim/.devin/skills/meta-brain-ops/scripts/meta_brain_tick.prompt.md"
if [ ! -f "$PROMPT_FILE" ]; then
  echo "$(date -u +%FT%TZ) FATAL: prompt file missing"
  exit 1
fi

cd "$HOME/cu130-slim" || exit 1

# swe-2-1-medium is the verified FREE tier (devin models, 2026-12-12).
# NOTE: --model validation fetches the model list — if that endpoint is
# unreachable the tick dies at arg parsing; treat rc=1 + "Unknown model"
# as a network symptom, not a bad name.
model="${META_BRAIN_MODEL:-swe-2-1-medium}"
permission_mode="${META_BRAIN_PERMISSION_MODE:-dangerous}"
echo "$(date -u +%FT%TZ) spawning meta-brain tick via $DEVIN_BIN (model $model, permission $permission_mode)"
out="$STATE/last-tick-out.txt"
KEEP_CLAIM=1
timeout 1500 "$DEVIN_BIN" --print --prompt-file "$PROMPT_FILE" \
  --model "$model" \
  --permission-mode "$permission_mode" \
  --respect-workspace-trust false >"$out" 2>&1
rc=$?
echo "$(date -u +%FT%TZ) tick done rc=$rc"

# --- post-run guards ---------------------------------------------------------
if grep -qiE "out_of_quota|insufficient.{0,20}quota|quota exceeded" "$out"; then
  touch "$BACKOFF"
  echo "$(date -u +%FT%TZ) QUOTA hit — backoff armed 12h"
  python3 "$HOME/scripts/tg_alert.py" ops "meta-brain: Devin quota exhausted — ticks backing off 12h" 2>/dev/null || true
fi

status=$(sed -n 's/^TICK-STATUS: //p' "$out" | tail -1 | tr -d '[:space:]')
summary=$(sed -n 's/^TICK-SUMMARY: //p' "$out" | tail -1)
echo "$(date -u +%FT%TZ) tick-status=${status:-none} summary=${summary:-none}"

if [ "$rc" -ne 0 ] && [ "$rc" -ne 124 ]; then
  python3 "$HOME/scripts/tg_alert.py" ops "meta-brain tick FAILED rc=$rc — see meta-brain-tick.log" 2>/dev/null || true
fi
# ESCALATE is relayed only if the agent did not already report itself — the
# prompt instructs self-reporting, so the wrapper logs but does not double-post.
exit 0
