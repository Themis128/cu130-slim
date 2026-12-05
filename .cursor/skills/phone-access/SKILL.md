---
name: phone-access
description: Access the Galaxy S22+ — ADB/uiautomator control + Termux SSH. `scripts/phone-mcp-server.py` exposes a phone MCP server for tool-driven UI automation (tap, text, dump, launch). Use alongside the phone-settings/oneui-drawer skills for drawer/settings work, and phone-termux for notification/clipboard/SMS reads.
---

# phone-access

Galaxy S22+ access layer. ADB + uiautomator2 drive the UI; Termux SSH
(`ssh 100.84.31.85` — tailnet sshd :8022, `u0_a357`; LAN `192.168.1.77` is unreachable from WSL) handles notification, clipboard, SMS,
and file ops.

## Scripts

- `scripts/phone-mcp-server.py` — the MCP server exposing ADB +
  uiautomator2 control (screen dump, tap, swipe, text, app launch, key
  events). Register in `.devin/mcp_config.json` for tool-driven
  automation; or call its helpers directly from scripts.

## Notes

- Wireless ADB can drop mid-session — re-arm via USB or the phone's
  developer options; the device id may change between USB and WiFi modes.
- Lock orientation to portrait before coordinate taps
  (`settings put system accelerometer_rotation 0; user_rotation 0`) —
  landscape breaks all coordinates.
- `uiautomator dump` path args get MSYS-mangled in Git Bash — use
  `exec-out screencap -p > file.png` for screenshots instead.
- Field-entry caveat learned the hard way: `input text` APPENDS at the
  cursor — use the field's own ✕ (clear) button first, never backspaces.

## screen.py — resilient screen driver (2026-10-31)

Fixes the three failure classes from the WebView drives:
- `find`/`tap`/`wait` re-dump per call — no stale coords
- `type` ladder: `input text` → termux `clipboard-set` + `KEYCODE_PASTE` → char-by-char `input keyevent` (WebView-proof)
- every adb call retries vsock drops

CLI: `screen.py texts|find "x"|tap "x"|type "x"|wait "x"|tapxy x y|dump`

- Wireless-debugging TLS lane over tailnet verified 2026-12-05: scan
  `100.84.31.85` for open TCP ports when mDNS is unavailable (it never crosses
  tailscale), `adb pair` with the fresh dialog code (regenerates each open),
  `adb connect` to the adbd port under Wireless debugging → "IP address & Port".
  Sometimes the pairing port itself becomes adbd after pairing. Full detail in
  `phone-adb-ops` + the `phone-ui-automation` global skill.
- Installed app inventory + per-service config state lives in the global
  `phone-apps-ops` skill (`~/.config/devin/skills/phone-apps-ops/SKILL.md`).
