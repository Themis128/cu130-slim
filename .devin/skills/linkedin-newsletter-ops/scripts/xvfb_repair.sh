#!/usr/bin/env bash
# xvfb_repair.sh — detect + repair the Xvfb zombie failure class inside
# dev-linkedin-browser-sidecar. "Zombie" = pgrep counts Xvfb but xdpyinfo
# cannot open :99, so x11vnc accepts websockets yet serves nothing
# (noVNC "failed to connect", empty RFB banner).
#
# Usage: xvfb_repair.sh [--check|--repair]   (default: check, repair if broken)
# Exit 0 = display healthy (or repaired), 1 = repair failed.
set -u
C=dev-linkedin-browser-sidecar

healthy() {
  docker exec "$C" sh -c 'DISPLAY=:99 xdpyinfo >/dev/null 2>&1'
}

case "${1:-auto}" in
  --check)
    healthy && { echo "xvfb:healthy"; exit 0; } || { echo "xvfb:broken"; exit 1; }
    ;;
esac

if healthy; then echo "xvfb:healthy"; exit 0; fi

echo "xvfb:broken — repairing"
# Kill zombie, clear the stale lock + unix socket (the two artifacts that
# block a fresh Xvfb after an unclean death).
docker exec "$C" sh -c 'pkill -9 Xvfb 2>/dev/null; rm -f /tmp/.X99-lock /tmp/.X11-unix/X99' >/dev/null 2>&1
docker exec -d "$C" sh -c 'Xvfb :99 -screen 0 1920x1080x24 >/tmp/xvfb.log 2>&1'
sleep 3
# Restart x11vnc/websockify so noVNC re-serves the fresh display.
docker exec "$C" sh -c 'pkill -9 x11vnc 2>/dev/null; pkill -f websockify 2>/dev/null' >/dev/null 2>&1
docker exec -d "$C" sh -c 'sleep 1; x11vnc -forever -shared -nopw -rfbport 5900 -display :99 -o /tmp/x11vnc.log >/dev/null 2>&1'
docker exec -d "$C" sh -c 'websockify --web /usr/share/novnc 6080 localhost:5900 >/tmp/websockify.log 2>&1'
sleep 4

if healthy; then
  echo "xvfb:repaired"
  exit 0
fi
echo "xvfb:repair-failed"
exit 1
