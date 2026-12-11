#!/usr/bin/env bash
# wsl-disk-audit.sh — read-only disk-estate report for Ubuntu-24.04.
# Usage: wsl -d Ubuntu-24.04 -e bash <skill>/scripts/wsl-disk-audit.sh
set -u
echo "=== fs ==="; df -h / | tail -1
echo "=== top-level ==="; du -xh --max-depth=1 / 2>/dev/null | sort -rh | head -12
echo "=== home ==="; du -xh --max-depth=1 "$HOME" 2>/dev/null | sort -rh | head -18
echo "=== docker ==="; docker system df 2>/dev/null
echo "=== stray windows-path dirs inside vhdx root ==="
for d in /c /d /e; do
  [ -d "$d/Users" ] && echo "STRAY: $d ($(du -xsh "$d" 2>/dev/null | cut -f1)) — copy meant for /mnt/c? verify, then rm"
done
echo "=== runner _work (size / last-job) ==="
for w in "$HOME"/actions-runners/*/_work; do
  [ -d "$w" ] || continue
  printf '%-60s %8s  %s\n' "$w" "$(du -xsh "$w" 2>/dev/null | cut -f1)" "$(stat -c %y "$w" | cut -d. -f1)"
done
echo "=== jobs in flight (Runner.Worker) ==="
pgrep -fc 'Runner.Worker' || echo 0
echo "=== dev caches ==="
du -xsh "$HOME"/.cache "$HOME"/.npm "$HOME"/.local/share/pnpm 2>/dev/null
echo "=== journal ==="; journalctl --disk-usage 2>/dev/null
echo "=== named dangling volumes (review before prune) ==="
for v in $(docker volume ls -qf dangling=true 2>/dev/null); do
  echo "$v" | grep -qE '^[0-9a-f]{64}$' || echo "NAMED-DANGLING: $v"
done
