#!/bin/bash
# Baked-in VNC/noVNC stack — human-login lane, self-healing.
#
# 2026-12-09 incident lessons baked in:
#  - stale /tmp/.X99-lock after an unclean container stop kills Xvfb on boot
#    ("server already running") while its process exit goes unnoticed — the
#    browser then fails every launch with "headed browser without a XServer"
#  - Xvfb can zombie: process alive, display dead — x11vnc accepts websocket
#    clients but serves nothing ("failed to connect" in noVNC)
#  => supervise all three daemons with restart loops and clean locks first.
set -m

DISPLAY_NUM="${XVFB_DISPLAY:-:99}"
export DISPLAY="$DISPLAY_NUM"
LOCK_FILE="/tmp/.X${DISPLAY_NUM#:}-lock"
UNIX_SOCK="/tmp/.X11-unix/X${DISPLAY_NUM#:}"

# Clean stale X artifacts from a previous unclean stop. A live Xvfb never
# exists at this point in the container lifecycle, so any lock is stale.
rm -f "$LOCK_FILE" "$UNIX_SOCK" 2>/dev/null

start_xvfb() {
  # shellcheck disable=SC2086
  Xvfb "$DISPLAY_NUM" -screen 0 "${XVFB_SCREEN:-1920x1080x24}" >/tmp/xvfb.log 2>&1 &
  echo $!
}

# Xvfb supervisor: restart when the process dies OR the display stops
# answering xdpyinfo (the zombie failure mode).
(
  while true; do
    if ! xdpyinfo -display "$DISPLAY_NUM" >/dev/null 2>&1; then
      pkill -9 Xvfb 2>/dev/null
      rm -f "$LOCK_FILE" "$UNIX_SOCK" 2>/dev/null
      start_xvfb
    fi
    sleep 5
  done
) &
XVFB_SUP_PID=$!

# Wait for the display to actually serve before depending on it.
for _ in $(seq 1 20); do
  xdpyinfo -display "$DISPLAY_NUM" >/dev/null 2>&1 && break
  sleep 0.5
done

# x11vnc supervisor — restarts on crash; harmless if already running since
# the -rfbport bind fails fast and the loop retries.
(
  while true; do
    if ! pgrep -f "x11vnc.*5900" >/dev/null 2>&1; then
      x11vnc -forever -shared -nopw -rfbport 5900 -display "$DISPLAY_NUM" \
        -o /tmp/x11vnc.log -bg >/dev/null 2>&1
    fi
    sleep 5
  done
) &
VNC_SUP_PID=$!

# websockify supervisor — same pattern.
(
  while true; do
    if ! pgrep -f "websockify.*${NOVNC_PORT:-6080}" >/dev/null 2>&1; then
      websockify --daemon --web /usr/share/novnc "${NOVNC_PORT:-6080}" \
        localhost:5900 >/dev/null 2>&1
    fi
    sleep 5
  done
) &
WS_SUP_PID=$!

trap "kill $XVFB_SUP_PID $VNC_SUP_PID $WS_SUP_PID 2>/dev/null; pkill -9 Xvfb 2>/dev/null" EXIT
exec node server.js
