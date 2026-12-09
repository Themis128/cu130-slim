#!/usr/bin/env bash
# Stage tiktok-pwa-engage Windows-side scripts to the Windows host.
# Canonical copies live in this repo; deployed copies live in
# C:\Users\tbaltzakis\devin-scripts\ (see Deployed-vs-canonical convention).
# Requires /mnt/c drvfs healthy — check `ls /mnt/c` first; on EIO the
# fsbridge is down and only a wsl --shutdown heals it (see
# wsl-fsbridge-ops).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="/mnt/c/Users/tbaltzakis/devin-scripts"
for f in "$DIR"/tt_pwa_engage.py; do
  cp "$f" "$DEST/$(basename "$f")"
  echo "staged $(basename "$f") -> $DEST"
done
