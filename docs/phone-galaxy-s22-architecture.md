# Galaxy S22+ — Phone Node Architecture

**Status**: canonical reference for the owner's Samsung Galaxy S22+ as an
infrastructure node of the Cloudless / SocialAuto platform.
**Verified**: 2026-12-06 (live device probes). Mirrors to Nextcloud
`SocialAuto/docs/repo/` via `sync-nextcloud-docs` (6h).

---

## 1. Device identity

| Fact | Value |
|---|---|
| Model | Samsung Galaxy S22+ — `SM-S906B` (codename `g0s`, Exynos 2200, international) |
| Serial | `RFCTA0AEKZP` |
| OS | Android 16, One UI 8.0 (`ro.build.version.oneui=80000`) |
| Build | `BP2A.250605.031.A3.S906BXXSOGZH3` |
| Security patch | 2026-08-05 |
| Storage | 113 GB / 225 GB used (~51%) |
| Device name | `Galaxy S22+` |
| Root | **Not rooted** — Knox intact; `persist.adb.tcp.port` and system-property writes are unavailable |
| Physical role | Owner's daily phone — **automation must yield to human use at all times** |

## 2. Network topology

```mermaid
flowchart LR
    subgraph tailnet["Tailscale tailnet"]
        phone["Galaxy S22+<br/>100.84.31.85"]
        win["Windows 11 host (office-1)<br/>WSL2 Ubuntu-24.04<br/>100.83.120.93"]
        omv["OMV NAS<br/>100.74.191.58"]
    end

    subgraph lan["Home LAN — COSMOTE1 Wi-Fi"]
        lanph["phone wlan0<br/>192.168.1.77/24"]
    end

    phone --- win
    phone --- omv
    lanph -. same device .- phone
    win -- "USB-C cable (recovery lane)" --- phone
```

| Interface | Address | Reachability |
|---|---|---|
| Tailscale (`com.tailscale.ipn`, always-on) | `100.84.31.85` | primary — reachable from WSL, workers, omv |
| Wi-Fi LAN (COSMOTE1) | `192.168.1.77/24` (DHCP) | LAN-only; **unreachable from WSL2** (NAT) |
| USB-C cable to Windows host | adb serial `RFCTA0AEKZP` | physical recovery lane, reboot-proof |

## 3. ADB connectivity architecture (triple redundancy + self-healing)

Hardened 2026-12-06. Three independent lanes plus an on-device watchdog:

```mermaid
flowchart TB
    subgraph lanes["ADB lanes (any one suffices)"]
        L1["Lane 1 — tcpip :5555<br/>adb connect 100.84.31.85:5555<br/>(pinned via USB 'adb tcpip 5555')"]
        L2["Lane 2 — TLS wireless debugging<br/>random high port, rotates<br/>discovered via mDNS _adb-tls-connect"]
        L3["Lane 3 — USB cable<br/>serial RFCTA0AEKZP<br/>survives reboot, zero config"]
    end

    KADB["KeepADB v1.16.0 (de.hohnepeople.keepadb)<br/>on-device watchdog"]
    KADB -- "BOOT_COMPLETED + 15-min keep-alive<br/>re-arms adb_wifi_enabled=1" --> L2

    subgraph keepcfg["KeepADB configuration (verified live)"]
        C1["Keep-Alive: ON"]
        C2["Security: Maximum — trusted Wi-Fi only"]
        C3["Trusted SSID: COSMOTE1 (BSSID 30:68:93:21:29:EF)"]
        C4["Perms: WRITE_SECURE_SETTINGS, notifications,<br/>location incl. background — all granted"]
        C5["Battery-optimization exempt"]
        C6["Webhook: OFF (mDNS + :5555 cover discovery)"]
    end
    KADB --- keepcfg
```

### Lane facts that cost time (do not rediscover)

- **Wireless-debugging TLS port rotates** on every toggle and sometimes
  spontaneously (observed: 42669 → 44567 → 33505 → 37603). Never hardcode.
  Discovery: `adb mdns services` **on the Windows host** works over LAN
  multicast (shows both `_adb._tcp` :5555 and `_adb-tls-connect`); mDNS does
  **not** cross tailscale — from WSL scan TCP 30000–47000 instead
  (`adb_rearm.py` automates last-port-then-scan).
- `adb tcpip 5555` does **not** survive reboot without root — but KeepADB
  re-arms wireless debugging automatically after boot on the trusted Wi-Fi,
  so `:5555` can be re-pinned **remotely**: connect TLS lane →
  `adb -s <ip>:<tlsport> tcpip 5555` → no cable, no screen touching.
- Keep-Alive only re-arms on COSMOTE1 (Maximum-security mode). Away from
  home Wi-Fi, wireless adb stays off until return — or cable lane.
- USB adb re-enumerates after reboot automatically (RSA key persists) —
  the cable is the bulletproof zero-touch lane, shelf-ware day-to-day.
- Pairing keys survive toggle flips; the pairing code regenerates every
  time the pairing dialog opens (stale codes fail `protocol fault`).
- WSL-native adb (`~/.local/bin/adb`) is required for `adb forward` —
  a Windows-side adb.exe forward is unreachable from WSL localhost.

### Fallback lane: Termux SSH

`sshd` on `:8022` (user `u0_a357`) — the no-ADB escape hatch. `Termux:Boot`
auto-starts it.

## 4. Role in the SocialAuto platform

The phone is an **active automation node**, not a passive device:

```mermaid
flowchart LR
    subgraph consumers["Stack consumers"]
        W["social-workers<br/>(adb keys at /run/li-adb-keys)"]
        AG["Agent sessions<br/>(Devin/Grok/Cursor)"]
        SK["phone-* skills"]
    end

    subgraph surfaces["Phone automation surfaces"]
        UI["uiautomator<br/>(dump/tap/type)"]
        SMS["content://sms/inbox<br/>+ notification shade"]
        CDP["phone-Chrome CDP<br/>chrome_devtools_remote"]
        APP["Official apps<br/>(Meta/IG/Threads/TikTok)"]
    end

    W & AG & SK --> surfaces

    UI --> ENG["Engagement lanes<br/>IG/FB/TikTok acts the APIs can't do"]
    SMS --> OTP["SMS/2FA OTP self-reads<br/>wa_verify, fb_code, phone_gmail_otp"]
    CDP --> WEB["Web auth drives<br/>threads.com session, OAuth bridges"]
    APP --> META["Meta trusted-device lane<br/>the ONLY surface Meta allows<br/>password recovery / checkpoints on"]
```

### Standing user rules (binding)

- **Meta drives run ONLY through the official phone apps** — never any
  browser — for interactive logins/OAuth consents/verifications.
- Phone-ADB engagement *acts* (likes/comments/follows) are the sanctioned
  exception to the all-posts-through-pipelines rule; posts never are.
- Automation **yields to human use**: pre-flight `dumpsys window |
  grep mCurrentFocus` before every batch; if the owner is in a call /
  camera / active foreground use, hand off — do not fight for focus.
  (2026-12-06 incident: a swipe landed in the owner's live Duo call sheet.)

## 5. Automation tooling chain

| Layer | Component | Location |
|---|---|---|
| Library | `phone-lib` (`phone` package — UiModule, dump parsing, node control) | `~/galaxy-s22-toolkit/phone-lib` |
| CLI | `tools/phone_ui.py` (status/dump/find/tap/type/shot), `tools/phone_cdp.py` | same repo |
| MCP server | `phone-access` skill `scripts/phone-mcp-server.py` | cu130-slim `.devin/skills` |
| Worker integration | adb RSA keys mounted at `/run/li-adb-keys` (`LINKEDIN_ADB_KEY_DIR`) | docker-compose |
| OTP bridges | `wa_verify.py`, `fb_code.py`, `phone_gmail_otp.py` | human-gate-bridges / phone-2fa-ops skills |
| Dashboard | FastAPI+WS on `http://100.83.120.93:8081` (Docker, host networking) | galaxy-s22-toolkit |
| Nightly pipeline | schtasks on Windows host: 03:00 diagnostics, 03:30 backup, 03:45 rollup | galaxy-s22-toolkit |

**Skill map** (read these before phone work):

| Skill | Scope | Home |
|---|---|---|
| `phone-ui-automation` | golden rules, coordinate scaling (×1.4917 screenshot↔device), input quirks, CDP-over-adb | user-global |
| `phone-apps-ops` | fleet app inventory, per-app login dances, endpoints | user-global |
| `gbp-phone-manager` | Google Business Profile verification drives | user-global |
| `phone-access` / `phone-adb-ops` / `phone-automation-ops` / `phone-ops` | repo-side adb/MCP automation | cu130-slim |
| `phone-2fa-ops` / `mail-code-fetch` | OTP retrieval lanes | cu130-slim |
| `phone-net-ops` | notification stack / tailnet PMTU / ntfy liveness | cu130-slim |
| `phone-web-auth-ops` | phone-Chrome CDP auth lanes, OIDC bridges | cu130-slim |
| `meta-phone-recovery-ops` | Meta Accounts Center recovery on the trusted device | cu130-slim |

## 6. On-device organization (verified 2026-12-06)

### Home screens (4 pages)

| Page | Contents |
|---|---|
| 1 (default) | Work row (Calendar, Outlook, Teams, Power Apps), platform row (Loop, Camera, Planner, **Cloudless** PWA), **Admin** + **IntraVox** PWAs, LinkedIn widget, Google search bar. Dock: Camera, Azure |
| 2 | Move to iOS, Windows App, Gallery, Photos, weather widget, TikTok Story widget |
| 3–4 | empty |

### App-drawer folders

`Samsung`, `Google`, **`Social`** (Instagram/Threads/Facebook/TikTok…),
`Government`, `Smart Home`, `Cameras`, `Nextcloud`, **`Cloudless.gr`**,
`Dev Tools`, `Shopping`, `Cisco`, `Epson`, `Watch & Read`, `Authentication`,
`Learn`, `Traveling`, `Wondershare`, `Money`, `Chat`, `Termux`, `M365`,
`Notes & Docs`, `AI`, `Create`, `Dating`, `Browsers`, `Work` — plus loose
apps on the last page.

**`Cloudless.gr` folder** — the self-hosted platform fleet (page 1):
Mobile SSH, Tailscale, Google Ads, AppFlowy, Nextcloud Passwords, Nextcloud,
ntfy, Pi-hole client, Talk, URSA, Deck; (page 2): DAVx⁵, **KeepADB**
(moved there 2026-12-06). Per-app service bindings, endpoints and login
quirks live in the `phone-apps-ops` skill — it is the operational truth
source; this doc intentionally does not duplicate it.

## 7. Security model

- Wireless debugging restricted to trusted Wi-Fi (KeepADB Maximum mode).
- adb RSA authorization: only the owner's hosts are keyed; pairing codes
  are single-use, time-boxed, and regenerate per dialog.
- Meta/Google/Apple sign-in, passwords, 2FA enrollment, payment, and
  ownership-claim steps are **human gates** — automation stops and hands
  off (phone-ui-automation golden rule).
- TOTP secrets that automation legitimately needs (Nextcloud, X) live in
  cu130-slim `.env` / the secret store — never extracted from the phone's
  biometric-locked authenticator.
- The phone's Chrome passes Google's "secure browser" attestation that
  desktop automation fails — a capability, and a reason the device is
  high-value: protect it accordingly.

## 8. Failure modes & recovery runbook

| Symptom | Cause | Fix |
|---|---|---|
| `adb connect …:5555` refused | tcpip died (reboot/restart) | scan TLS port 30000–47000 on `100.84.31.85` → connect → `adb -s … tcpip 5555` |
| TLS port unknown / rotated | normal rotation | `adb mdns services` on Windows host; or TCP scan from WSL |
| Wireless debugging off entirely | toggled/rebooted off trusted Wi-Fi | wait for COSMOTE1 (KeepADB re-arms) or cable lane |
| Everything dead | worst case | USB cable → `adb -s RFCTA0AEKZP tcpip 5555` → all lanes restored |
| adb connects but taps land nowhere | another app holds focus / owner using phone | pre-flight `mCurrentFocus`; hand off if human-active |
| uiautomator dump empty/stale | dump+cat race | retry after ~1s (`ui_nodes: 0` means retry) |
| 0-byte screenshot pull | screencap write race | check size, re-pull |
| Chrome CDP dead | Chrome killed (memory pressure) | relaunch Chrome, re-`adb forward tcp:19333` |
| SMS lane silent since 2023-04 | carrier/SIM-level dead (documented) | not fixable in software — use WhatsApp/email code lanes instead |

## 9. Change log

| Date | Change |
|---|---|
| 2026-12-06 | KeepADB v1.16.0 installed + armed (checksum-verified); `adb tcpip 5555` pinned via USB; triple-redundancy battle-tested; KeepADB icon filed in the Cloudless.gr drawer folder; initial version of this document |
| 2026-12-05 | Fleet-app inventory + login dances documented (`phone-apps-ops`); tailnet wireless-debugging lane verified; Pi-hole/URSA/ntfy bindings fixed |
