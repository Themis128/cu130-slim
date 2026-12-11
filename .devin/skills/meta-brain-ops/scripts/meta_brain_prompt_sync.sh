#!/bin/bash
# meta_brain_prompt_sync.sh — keep deployed meta-brain tick copies in sync
# with the canonical repo copies. The tick wrappers prefer ~/scripts over
# the repo path, so when repo files change the deployed copies rot (the
# 2026-12-11 incidents: routing prompt fixes landed in-repo but ticks ran
# a stale prompt; the Windows wrapper diverged for hours mid-refactor).
# Runs from cron a few minutes before the tick slots; also covers the
# Windows ~/scripts copies via /mnt/c. Canonical = WSL main checkout
# (agents pull it constantly; it is never behind a Windows mirror).
SKILL="$HOME/cu130-slim/.devin/skills/meta-brain-ops/scripts"
LOG="$HOME/logs/meta-brain-prompt-sync.log"
mkdir -p "$HOME/logs"
ts() { date -u +%FT%TZ; }
sync_one() {
  local canon="$1" dst="$2"
  [ -s "$canon" ] || { echo "$(ts) SKIP canonical missing: $canon" >> "$LOG"; return; }
  cmp -s "$canon" "$dst" 2>/dev/null && return
  if cp "$canon" "$dst" 2>/dev/null; then
    echo "$(ts) synced -> $dst" >> "$LOG"
  else
    echo "$(ts) WARN copy failed -> $dst" >> "$LOG"
  fi
}
sync_one "$SKILL/meta_brain_tick.prompt.md" "$HOME/scripts/meta_brain_tick.prompt.md"
sync_one "$SKILL/meta_brain_tick.prompt.md" "/mnt/c/Users/tbaltzakis/scripts/meta_brain_tick.prompt.md"
sync_one "$SKILL/meta_brain_tick_win.py" "/mnt/c/Users/tbaltzakis/scripts/meta_brain_tick_win.py"
sync_one "$SKILL/meta_brain_tick.sh" "$HOME/scripts/meta_brain_tick.sh"
exit 0
