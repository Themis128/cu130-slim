# phone-adb-ops

Galaxy S22+ (SM-S906B) ADB access — three lanes, entrypoints
`scripts/phone_adb.py` (tcpip/USB) + `scripts/adb_wireless.py`
(Android 11+ TLS wireless debugging) — mirrored under `.cursor/skills/`.

## The lanes

| Lane | Transport | adb binary | Serial |
|---|---|---|---|
| `usb` | USB-C cable | **Windows** `adb.exe` (WSL2 cannot see USB) | `RFCTA0AEKZP` |
| `net` | Tailscale wireless ADB — TLS port ROTATES (42631 on 2026-11-28) | WSL `adb` | `100.84.31.85:<port>` — `adb_rearm.py` discovers |
| `tls` | Developer-options **Wireless debugging** (mDNS TLS, rotating port) | WSL `adb` | discovered per-session, e.g. `192.168.1.77:46439` |

**WSL2 has no USB passthrough** — the Linux `adb` never sees the cable.
Always route USB serials through the Windows platform-tools:

```
/mnt/c/Users/tbaltzakis/Android/Sdk/platform-tools/adb.exe
```

(`phone_adb.py` auto-detects it; `PHONE_ADB_EXE` overrides.)

## TLS wireless-debugging lane (`adb_wireless.py`)

When the user toggles **Developer options → Wireless debugging** (or the
phone reboots), adbd stops listening on `:5555` and only speaks TLS on a
random mDNS port that changes every toggle. `phone_adb.py`'s `net` lane
goes dark; use:

```bash
W=.devin/skills/phone-adb-ops/scripts/adb_wireless.py
python3 $W status       # live devices + which lane is up + mDNS endpoints
python3 $W discover     # _adb-tls-pairing / _adb-tls-connect IP:port list
python3 $W connect      # discover → adb connect (auto)
python3 $W pair --code 123456   # first-time pair; --auto scrapes the dialog
```

- Pairing is one-time per host key; after `adb pair` succeeds, `connect`
  works until the toggle flips or keys rotate.
- The connect port rotates — never hardcode it; always `discover`/`connect`.
- mDNS needs same L2 subnet (LAN), NOT tailnet — BUT pairing+connect works fine over tailnet without mDNS (verified 2026-12-05): scan the tailnet IP `100.84.31.85` for open TCP ports, `adb pair` on the pairing port with the fresh 6-digit dialog code, `adb connect` on the adbd port shown under Wireless debugging. LAN `192.168.1.77` is actually UNREACHABLE from WSL — tailnet is the only working wireless lane. Ports rotate per toggle/dialog; pairing codes regenerate each dialog open.
- Legacy `:5555` and TLS can coexist; `status` reports which is live.

## Usage (`phone_adb.py`)

```bash
S=.devin/skills/phone-adb-ops/scripts/phone_adb.py
python3 $S devices                     # both lanes' live devices
python3 $S shell getprop ro.product.model
python3 $S --lane net shell wm size    # force tailnet
python3 $S tcpip                       # USB → re-enable wireless ADB
```

Auto-pick order: USB first, then any connected tailnet `100.*` serial
(`_pick_serial` reads `adb devices` — port-agnostic), then LAN.
Recovery: `phone-access/scripts/adb_rearm.py` tries the last-known port
(`~/.local/state/phone-adb-port`, seeded 42631), then a parallel TCP scan
of 20k-60k for the rotated TLS port, then Termux/settings fallbacks.

## Re-enabling wireless ADB

`adb tcpip 5555` only works over USB (or an existing session). Run
`phone_adb.py tcpip` with the cable attached — it switches adbd to TCP
mode and connects over tailnet. Wireless debugging toggles itself off
when the cable session ends (`adb_usb` mode); `tcpip` persists until
reboot or the wireless-debugging toggle is switched.

## Consumers

- `telegram-archive-ops/scripts/tg_login_phone.py` — same dual-lane
  logic inline (USB via adb.exe, tailnet fallback) for the Telegram
  login-code fetch.
- `phone-2fa-ops`, `phone-net-ops`, `phone-ui-automation` — read codes,
  TOTP, notifications via `dumpsys`/`uiautomator`; use `phone_adb.py
  shell …` or call `adb_bin()`/`serials()` from this script's dir.

## Gotchas

- Offline entries in `adb devices` are filtered (only `\tdevice` rows).
- `adb kill-server` on Windows does NOT affect the WSL adb server —
  they are separate daemons with separate device lists.
- Phone battery: wireless ADB dies with doze; USB is the reliable lane
  for long sessions. Keep the cable for login/2FA flows.
- Never commit serials/keys — `~/.android/adbkey*` stays on the host.

## Termux SSH fallback (all ADB lanes dead)

When net+tls+usb all refuse (wireless debugging toggled off), Termux's
SSH daemon still answers — `~/.ssh/config` has Host blocks:

    ssh -p 8022 -i ~/.ssh/id_ed25519_phone u0_a357@100.84.31.85   # tailnet
    ssh -p 8022 -i ~/.ssh/id_ed25519_phone u0_a357@192.168.1.77   # LAN

What Termux CAN do: `am start` intents, read files, run `termux-*`
helpers. What it CANNOT do (no root, uid-gated): toggle wireless
debugging (`settings put global adb_wifi_enabled` → SecurityException),
`setprop service.adb.tcp.port`, `su`.

To minimize the human step, pre-open the right Settings page for the
user — verified working intents on One UI (S22+, 2026-12-03):

    am start -a android.settings.APPLICATION_DEVELOPMENT_SETTINGS   # Dev options (wireless debugging lives here)
    # NOT android.settings.WIRELESS_DEBUGGING_SETTINGS — unresolved on One UI

Then the user only scrolls to "Wireless debugging" and taps. After the
toggle, run `adb_wireless.py discover`/`connect` — the TLS port rotates.
