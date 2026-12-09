#!/bin/bash
# Baked-in VNC/noVNC stack — human-login lane.
# Xvfb on a fixed display so x11vnc can always find it (xvfb-run -a rotates
# the display number across browser restarts, which orphaned the injected
# x11vnc during the 2026-12-09 relogin).
set -m
Xvfb "${XVFB_DISPLAY:-:99}" -screen 0 "${XVFB_SCREEN:-1920x1080x24}" &
XVFB_PID=$!
sleep 1
export DISPLAY="${XVFB_DISPLAY:-:99}"
x11vnc -forever -shared -nopw -rfbport 5900 -display "$DISPLAY" -o /tmp/x11vnc.log -bg
websockify --daemon --web /usr/share/novnc "${NOVNC_PORT:-6080}" localhost:5900
trap "kill $XVFB_PID 2>/dev/null" EXIT
exec node server.js
