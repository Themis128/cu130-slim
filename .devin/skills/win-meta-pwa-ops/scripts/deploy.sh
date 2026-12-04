#!/usr/bin/env bash
# Stage win-meta-pwa-ops Windows-side scripts to the Windows host.
# Canonical copies live in this repo; deployed copies live in
# C:\Users\tbaltzakis\devin-scripts\ (see Deployed-vs-canonical convention).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="/mnt/c/Users/tbaltzakis/devin-scripts"
for f in "$DIR"/win_uia.py; do
  cp "$f" "$DEST/$(basename "$f")"
  echo "staged $(basename "$f") -> $DEST"
done
