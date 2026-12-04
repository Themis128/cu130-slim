#!/usr/bin/env bash
# pwa_drive.sh — WSL orchestrator for Windows Meta PWAs/Store apps.
#
#   pwa_drive.sh launch  <facebook|instagram|threads|whatsapp>
#   pwa_drive.sh state   <app>        -> login-wall | authenticated | unknown
#   pwa_drive.sh shot    <app> [png]  -> PrintWindow capture to a file
#   pwa_drive.sh login   <app>        -> blind-fill email+password, submit, report
#
# Credentials: reads META_USER + candidate passwords from the social_secrets
# store (via social-api decrypt) or falls back to .env mirrors. Never prints
# secrets — the password is staged to a Windows temp file, typed, deleted.
set -euo pipefail

DS='C:\Users\tbaltzakis\devin-scripts'
source ~/scripts/win-hidden.sh

declare -A APPID=(
  [facebook]='FACEBOOK.FACEBOOK_8xx8rvfyw5nnt!App'
  [instagram]='Facebook.InstagramBeta_8xx8rvfyw5nnt!App'
  [threads]='Instagram.ThreadsanInstagramapp_j6x8nmkwhnr18!App'
  [whatsapp]='5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App'
)
declare -A WINTITLE=(
  [facebook]='Facebook'
  [instagram]='Instagram'
  [threads]='Threads'
  [whatsapp]='WhatsApp'
)

app="${2:?app required: facebook|instagram|threads|whatsapp}"
sub="${1:?subcommand: launch|state|shot|login}"
title="${WINTITLE[$app]}"
appid="${APPID[$app]}"

wcall() { winps -NoProfile -Command "python $DS\\win_uia.py $*"; }

case "$sub" in
  launch)
    wincmd /c start "" "shell:AppsFolder\\$appid" || true
    wcall wait-title "$title" 20
    ;;
  state)
    txt=$(wcall text "$title")
    echo "$txt"
    if echo "$txt" | grep -qiE 'log in|sign up|incorrect|forgot password|create new account|σύνδεση'; then
      echo '=> login-wall'
    else
      echo '=> authenticated-or-unknown'
    fi
    ;;
  shot)
    out="${3:-/tmp/${app}_pwa.png}"
    wcall shot "$title" "C:\\Users\\tbaltzakis\\devin-scripts\\${app}_pwa.png"
    cp "/mnt/c/Users/tbaltzakis/devin-scripts/${app}_pwa.png" "$out"
    echo "shot -> $out"
    ;;
  login)
    email="${META_USER:-baltzakis.themis@gmail.com}"
    pw="${META_PW:?META_PW env required (candidate password)}"
    # stage password to Windows temp file (no secrets on cmdline)
    printf '%s' "$pw" > "/mnt/c/Users/tbaltzakis/devin-scripts/_pw_tmp.txt"
    wcall activate "$title"
    sleep 1
    # facebook.com/login autofocuses the email field; IG's web login does too.
    wcall type "$email"
    wcall key '{TAB}'
    winps -NoProfile -Command 'python -c "import uiautomation as auto; auto.SendKeys(open(r\"C:\\Users\\tbaltzakis\\devin-scripts\\_pw_tmp.txt\").read(), interval=0.02)"'
    rm -f "/mnt/c/Users/tbaltzakis/devin-scripts/_pw_tmp.txt"
    wcall key '{ENTER}'
    sleep 6
    "$0" state "$app"
    ;;
esac
