#!/usr/bin/env bash
# Fire sidecar /login/start, then watch the phone's notification shade +
# LinkedIn app for the device-approval prompt and tap Approve/Yes.
# Runs up to 3 rounds (LinkedIn may rate-limit repeated pushes).
set -u
LOG=$HOME/logs/li-device-approve.log
mkdir -p "$HOME/logs"
log(){ echo "[$(date -u +%H:%M:%SZ)] $*" >> "$LOG"; }
tg(){ python3 /home/tbaltzakis/cu130-slim/.devin/skills/telegram-alert-ops/scripts/tg_alert.py "$1" "$2" >>"$LOG" 2>&1; }

phone(){ adb devices | awk 'NR==2{print $1}'; }
P=$(phone)
[ -z "$P" ] && { log "no phone"; tg P2 "li-device-approve: phone unreachable via ADB"; exit 1; }
log "phone=$P"

for round in 1 2 3; do
  log "round $round: firing /login/start"
  docker exec dev-linkedin-browser-sidecar node -e '
    const u=process.env.LINKEDIN_EMAIL,p=process.env.LINKEDIN_PASSWORD;
    fetch("http://127.0.0.1:9225/login/start",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({username:u,password:p,method:"email"})}).then(r=>r.json()).then(j=>console.log(JSON.stringify({stage:j.stage,logged_in:j.logged_in}))).catch(e=>console.log("ERR",e.message))' >> "$LOG" 2>&1 &
  LOGINPID=$!

  # watch notifications + app UI for approval prompt for ~4 min
  for i in $(seq 1 24); do
    sleep 10
    # check shade for linkedin approval notification
    nd=$(adb -s "$P" shell dumpsys notification --noredact 2>/dev/null)
    if echo "$nd" | grep -iE "com.linkedin.android" | grep -iqE "onay|approve|doğrula|verify|giriş|sign.?in|istek|request"; then
      log "approval-ish notification seen — opening shade"
      adb -s "$P" shell cmd statusbar expand-notifications >/dev/null 2>&1
      sleep 2
      adb -s "$P" shell uiautomator dump /sdcard/appr.xml >/dev/null 2>&1
      # find approve-ish node bounds and tap
      TAP=$(adb -s "$P" shell cat /sdcard/appr.xml | python3 -c "
import sys,re
x=sys.stdin.read()
for m in re.finditer(r'text=\"([^\"]*)\"[^>]*bounds=\"\[(\d+),(\d+)\]\[(\d+),(\d+)\]\"',x):
    t,x1,y1,x2,y2=m.groups()
    if re.search(r'onay|approve|evet|yes|izin ver|allow|doğrula',t,re.I):
        print((int(x1)+int(x2))//2,(int(y1)+int(y2))//2); break
" 2>/dev/null)
      if [ -n "$TAP" ]; then
        adb -s "$P" shell input tap $TAP
        log "tapped approve at $TAP"
        tg P2 "li-device-approve: tapped LinkedIn approval on phone — watching for login result"
      else
        log "notification seen but no approve button found in shade"
      fi
      break
    fi
    # proactive in-app check: LinkedIn's "Was this you?" approval can surface
    # as an in-app interstitial without a shade notification ever arriving
    # (observed 2026-12-10 — 3 rounds, zero pushes on the phone). Open the
    # app twice per round and look for the approval surface directly.
    if [ "$i" = "4" ] || [ "$i" = "16" ]; then
      adb -s "$P" shell am start -n com.linkedin.android/.authenticator.LaunchActivityDefault >/dev/null 2>&1
      sleep 4
      adb -s "$P" shell uiautomator dump /sdcard/appr.xml >/dev/null 2>&1
      HIT=$(adb -s "$P" shell cat /sdcard/appr.xml | python3 -c "
import sys,re
x=sys.stdin.read()
txt=' '.join(re.findall(r'text=\"([^\"]*)\"',x))
if re.search(r'onay|approve|doğrula|was this you|it.?s me|giriş isteği|sign.?in request',txt,re.I):
    for m in re.finditer(r'text=\"([^\"]*)\"[^>]*bounds=\"\[(\d+),(\d+)\]\[(\d+),(\d+)\]\"',x):
        t,x1,y1,x2,y2=m.groups()
        if re.search(r'onay|approve|evet|yes|izin|doğrula|it.?s me|tamam|ok',t,re.I):
            print((int(x1)+int(x2))//2,(int(y1)+int(y2))//2); break
" 2>/dev/null)
      if [ -n "$HIT" ]; then
        adb -s "$P" shell input tap $HIT
        log "tapped in-app approval at $HIT (proactive open)"
        tg P2 "li-device-approve: approved LinkedIn sign-in inside app (proactive)"
        adb -s "$P" shell input keyevent KEYCODE_HOME >/dev/null 2>&1
        break
      fi
      adb -s "$P" shell input keyevent KEYCODE_HOME >/dev/null 2>&1
    fi
    # also check if LinkedIn app itself shows approval UI (heads-up may auto-open app)
    foc=$(adb -s "$P" shell dumpsys window 2>/dev/null | grep mCurrentFocus)
    if echo "$foc" | grep -q "linkedin.android"; then
      adb -s "$P" shell uiautomator dump /sdcard/appr.xml >/dev/null 2>&1
      HIT=$(adb -s "$P" shell cat /sdcard/appr.xml | python3 -c "
import sys,re
x=sys.stdin.read()
txt=' '.join(re.findall(r'text=\"([^\"]*)\"',x))
if re.search(r'onay|approve|doğrula|verify.{0,20}(sign|giriş)|bu sen misin|was this you',txt,re.I):
    for m in re.finditer(r'text=\"([^\"]*)\"[^>]*bounds=\"\[(\d+),(\d+)\]\[(\d+),(\d+)\]\"',x):
        t,x1,y1,x2,y2=m.groups()
        if re.search(r'onay|approve|evet|yes|izin|doğrula|verify',t,re.I):
            print((int(x1)+int(x2))//2,(int(y1)+int(y2))//2); break
" 2>/dev/null)
      if [ -n "$HIT" ]; then
        adb -s "$P" shell input tap $HIT
        log "tapped in-app approve at $HIT"
        tg P2 "li-device-approve: approved LinkedIn sign-in inside app"
        break
      fi
    fi
  done
  wait $LOGINPID 2>/dev/null
  stage=$(tail -1 "$LOG" | grep -oE '"stage":"[a-z_]+"' | tail -1)
  log "round $round login result: $stage"
  # if stage=enter_code or done, stop — handled elsewhere
  case "$stage" in *enter_code*|*done*) tg P2 "li-device-approve: login reached $stage — verify watcher takes over"; exit 0;; esac
  sleep 30
done
tg P3 "li-device-approve: 3 rounds, no approval prompt found on phone — check LinkedIn notification settings"
log "exhausted"
