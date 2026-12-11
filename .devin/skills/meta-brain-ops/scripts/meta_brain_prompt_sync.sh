#!/bin/bash
# meta_brain_prompt_sync.sh — keep deployed meta-brain prompt copies in sync
# with the canonical repo copy. The tick wrappers prefer ~/scripts over the
# repo path, so when the repo prompt changes the deployed copies rot (the
# 2026-12-11 incident: routing fixes landed in-repo but ticks ran the stale
# prompt). Runs from cron a few minutes before the tick slots; also covers
# the Windows ~/scripts copy via /mnt/c. Canonical = WSL main checkout
# (agents pull it constantly; it is never behind a Windows mirror).
CANON="$HOME/cu130-slim/.devin/skills/meta-brain-ops/scripts/meta_brain_tick.prompt.md"
LOG="$HOME/logs/meta-brain-prompt-sync.log"
mkdir -p "$HOME/logs"
ts() { date -u +%FT%TZ; }
if [ ! -s "$CANON" ]; then
  echo "$(ts) SKIP canonical missing/empty: $CANON" >> "$LOG"
  exit 0
fi
for dst in "$HOME/scripts/meta_brain_tick.prompt.md" "/mnt/c/Users/tbaltzakis/scripts/meta_brain_tick.prompt.md"; do
  if cmp -s "$CANON" "$dst" 2>/dev/null; then
    continue
  fi
  if cp "$CANON" "$dst" 2>/dev/null; then
    echo "$(ts) synced -> $dst" >> "$LOG"
  else
    echo "$(ts) WARN copy failed -> $dst" >> "$LOG"
  fi
done
exit 0
