#!/usr/bin/env bash
# render-watch.sh — scheduled check that pending AI-video renders actually
# fire. Runs the in-container render_watch probe; on failure (rc=1) spawns
# a bounded headless Devin agent to diagnose + apply safe fixes, and sends a
# Telegram alert either way.
#
# Cron (self-expiring window — remove after renders land):
#   */20 22-23 6 12 * /home/tbaltzakis/cu130-slim/scripts/render-watch.sh >>/home/tbaltzakis/logs/render-watch.log 2>&1
set -u

REPO="$HOME/cu130-slim"
LOG="$HOME/logs/render-watch.log"
TG="$REPO/.devin/skills/telegram-alert-ops/scripts/tg_alert.py"
PROMPT_TMPL="$REPO/scripts/render-watch-agent.prompt.md"
WATCH_PY="$REPO/.devin/skills/video-render-recovery/scripts/render_watch.py"
LOCK="$HOME/.local/state/render-watch.lock"
AGENT_TIMEOUT=1800
mkdir -p "$HOME/.local/state" "$HOME/logs"

exec 9>"$LOCK"
flock -n 9 || { echo "$(date -u +%FT%TZ) another render-watch running — skip"; exit 0; }

echo "=== $(date -u +%FT%TZ) render-watch ==="

# --- run the in-container probe -------------------------------------------
out=$(docker exec -i social-api python - < "$WATCH_PY" 2>&1)
rc=$?
echo "$out"

if [ "$rc" -eq 0 ]; then
  echo "$(date -u +%FT%TZ) ok — no agent needed"
  # Renders landed (no draft post still carries pending_video_task) —
  # retire this watcher's own cron line so the window doesn't linger.
  if echo "$out" | grep -q "no draft posts with pending_video_task"; then
    if crontab -l 2>/dev/null | grep -q 'cu130-slim/scripts/render-watch.sh'; then
      crontab -l 2>/dev/null | grep -v 'cu130-slim/scripts/render-watch.sh' | crontab -
      echo "$(date -u +%FT%TZ) renders landed — cron line removed"
      /usr/bin/python3 "$TG" ops "render-watch: all pending video renders landed — watcher cron retired" >>"$LOG" 2>&1 || true
    fi
  fi
  exit 0
fi

# --- attention: alert + dispatch agent ------------------------------------
echo "$(date -u +%FT%TZ) attention — alerting + dispatching agent"
summary=$(echo "$out" | grep -E "ATTENTION|VERDICT|post |comfyui" | tail -12 | tr '\n' ' ' | cut -c1-600)
/usr/bin/python3 "$TG" ops "render-watch: video renders need attention — $summary" >>"$LOG" 2>&1 || true

# resolve devin binary (same lanes as pr-agent-sweep.sh)
DEVIN_BIN="${DEVIN_BIN:-}"
if [ -z "$DEVIN_BIN" ]; then
  for cand in "$(command -v devin 2>/dev/null)" \
              "$HOME/.local/bin/devin" \
              "$HOME"/.devin-server/bin/*/extensions/windsurf/devin/bin/devin \
              "$HOME"/.devin-server/bin/*/bin/remote-cli/devin-desktop; do
    [ -n "$cand" ] && [ -x "$cand" ] && DEVIN_BIN="$cand" && break
  done
fi

if [ -n "$DEVIN_BIN" ] && timeout 30 "$DEVIN_BIN" auth status 2>&1 | grep -qv "not logged in"; then
  prompt="$(cat "$PROMPT_TMPL")
$out"
  echo "$(date -u +%FT%TZ) spawning devin agent via $DEVIN_BIN"
  cd "$REPO" || exit 1
  timeout "$AGENT_TIMEOUT" "$DEVIN_BIN" --print "$prompt" \
    --respect-workspace-trust false >>"$LOG" 2>&1
  echo "$(date -u +%FT%TZ) agent done rc=$?"
else
  echo "$(date -u +%FT%TZ) devin unavailable/logged out — alert only"
fi
exit 1
