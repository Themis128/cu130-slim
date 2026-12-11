#!/usr/bin/env bash
# wsl-disk-clean.sh — safe cleanup inside Ubuntu-24.04.
#   (default)   dry-run: prints every action, changes nothing
#   --fix       safe tier: journal vacuum, apt clean, user caches, old logs,
#               runner _work contents (skipped if a Runner.Worker job is live)
#   --deep      --fix + docker system prune -af + pnpm store removal
# Never touches: named docker volumes, repos, project dirs, backups.
# Run: wsl -d Ubuntu-24.04 -u root -e bash <skill>/scripts/wsl-disk-clean.sh [--fix|--deep]
set -u
FIX=0; DEEP=0
for a in "$@"; do case "$a" in --fix) FIX=1;; --deep) DEEP=1; FIX=1;; esac; done
[ "$FIX" = 0 ] && echo "# DRY-RUN — pass --fix to apply"
run() { echo "+ $*"; if [ "$FIX" = 1 ]; then eval "$*"; fi }

echo "# tier-safe"
run "journalctl --vacuum-size=150M"
run "apt-get clean"
run "rm -rf '$HOME/.cache' '$HOME/.npm/_cacache'"
run "find /var/log -type f \( -name '*.gz' -o -name '*.[0-9]' -o -name '*.old' \) -delete"

echo "# runner _work"
if pgrep -f 'Runner.Worker' >/dev/null 2>&1; then
  echo "SKIP: runner job in flight — rerun later"
else
  run "rm -rf $HOME/actions-runners/*/_work/*"
fi

echo "# stray windows-path dirs (REPORT ONLY — verify before rm)"
for d in /c /d /e; do
  [ -d "$d/Users" ] && echo "STRAY: $d ($(du -xsh "$d" 2>/dev/null | cut -f1)) — verify contents, then: rm -rf $d"
done

if [ "$DEEP" = 1 ]; then
  echo "# deep tier"
  run "docker system prune -af"
  run "rm -rf '$HOME/.local/share/pnpm'"
fi
echo "=== after ==="; df -h / | tail -1
