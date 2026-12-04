#!/usr/bin/env bash
# meta_mail_code.sh — fetch the newest Meta login/reset code from
# baltzakis.themis@gmail.com. Polls each Meta code-sender in turn until
# one returns a code or the total budget expires.
#
# Usage: meta_mail_code.sh [--timeout SECS] [--exclude 123456,654321]
# Prints the code on stdout, or NONE. Requires ~/scripts/win-hidden.sh
# and the Windows-side Gmail OAuth token (devin secrets — already set up
# for mail-code-fetch).
set -euo pipefail

TIMEOUT=120
EXCLUDE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --timeout) TIMEOUT="$2"; shift 2 ;;
    --exclude) EXCLUDE="$2"; shift 2 ;;
    *) echo "unknown arg $1" >&2; exit 2 ;;
  esac
done

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$SKILL_DIR/../../mail-code-fetch/scripts/gmail_code_fetch.py"
DST='/mnt/c/Users/tbaltzakis/devin-scripts/gmail_code_fetch.py'
cp -f "$SRC" "$DST"

# shellcheck source=/dev/null
source ~/scripts/win-hidden.sh

# Meta code-bearing senders, most-common first. Pattern matches the
# code wherever it appears in the Subject.
SENDERS=(security@facebookmail.com
         notification@facebookmail.com
         noreply@facebookmail.com
         security@mail.instagram.com
         no-reply@mail.instagram.com
         accounts@meta.com
         facebookmail.com
         instagram.com)
PATTERN='([0-9]{5,8})'
PER=$((TIMEOUT / ${#SENDERS[@]}))
[ "$PER" -lt 8 ] && PER=8

for s in "${SENDERS[@]}"; do
  out=$(winps -NoProfile -Command \
    "python C:\\Users\\tbaltzakis\\devin-scripts\\gmail_code_fetch.py --from $s --pattern \"$PATTERN\" --exclude \"$EXCLUDE\" --timeout $PER" \
    2>/dev/null | tail -1) || true
  if [ -n "$out" ] && [ "$out" != "NONE" ]; then
    echo "$out"
    exit 0
  fi
done
echo NONE
exit 1
