---
name: linkedin-phone-ops
description: LinkedIn personal-account DMs through the Galaxy S22+ native app over ADB — the fallback lane when the browser sidecar (:9225) is circuit-open/session-dead and debug Chrome (:9229) is down. Covers message search, thread read, clipboard-paste send (Greek/non-ASCII safe), and the reply watcher. Use for "DM/reply to X on LinkedIn", "did X reply", or when linkedin-messaging-ops lanes are all throttled.
---

# LinkedIn Phone Ops (Galaxy S22+ ADB lane)

LinkedIn has **no DM API** for personal accounts. Primary lane is the
browser sidecar (`linkedin-messaging-ops`). This skill is the **phone-app
fallback**: the owner's Galaxy S22+ has the LinkedIn app
(`com.linkedin.android`) logged in and healthy even when every browser
lane is throttled (verified 2026-12-10 — sidecar `RATE_LIMITED` /
`sidecar-relogin failed`, MCP 429, Chrome on the phone logged out).

Tool: `scripts/li_phone.py` — stdlib-only driver over wireless ADB +
Termux clipboard. Prerequisites: phone-access / phone-ui-automation
skills (ADB over tailnet `100.84.31.85`, cover must be OPEN, phone
UNLOCKED). If `phone_ui.py status` shows `covered: True` or a
`CoverHomeActivity`/keyguard focus → ask the user to open/unlock first.

## Commands

```bash
S=.devin/skills/linkedin-phone-ops/scripts/li_phone.py
python3 $S status                 # focus/cover/nodes sanity
python3 $S open                   # normalize to Messaging search screen
python3 $S search "Papadellis"    # type query, list People + Messages hits
python3 $S open-thread "Yannis Vitzilaios"
python3 $S read -n 10 --scroll 8  # scroll thread bottom, print last msgs
python3 $S send "message text"    # or send @/path/file
python3 $S watch "Name A" "Name B" --scroll 6 [--tg]
```

`watch` prints `OK|name|...`, `SKIP|name|reason` (busy/locked/thread not
found), `ERR|name|...`, or `ALERT|name|sender|body` on a NEW inbound
message (deduped by signature in `~/.local/state/li-reply-watch/state.json`).
`--tg` fires `telegram-alert-ops/scripts/tg_alert.py` (P2) per alert.

Cron (reply watch, every 30 min):

```cron
17,47 * * * * /usr/bin/python3 /home/tbaltzakis/cu130-slim/.devin/skills/linkedin-phone-ops/scripts/li_phone.py watch "Konstantinos Papadellis" "Yannis Vitzilaios" --scroll 6 --tg >> /home/tbaltzakis/logs/li-reply-watch-cron.log 2>&1
```

## How it works (verified node ids, app v4.1.1280)

- Feed → Messaging: top-right `desc='messaging'` / `id=home_messaging`.
- Search: `id=pill_inbox_search_box` ("Search messages") → EditText
  `id=messaging_conversation_search_list_toolbar_edit_te`; clear via
  `..._clear_b`. Results split **People** (`people_result_name`) and
  **Messages** (`messaging_conversation_list_item_container`, match on
  `content-desc` which embeds name+preview+timestamp).
- Thread: `messaging_toolbar_title`, messages in `id=message_list`
  RecyclerView — scroll with `input swipe 540 1800 540 400 350` inside
  it; senders `id=sender_name`, bodies `id=body`, day headers
  `id=messaging_header_time`. Composer EditText
  `id=messaging_keyboard_text_input_container`; Send appears as
  `content-desc='Send'` once text is present (ENTER also sends).
- Long threads (years of history): always scroll to bottom before
  reading/sending — the list opens at the TOP.

## Non-ASCII send path (REQUIRED for Greek)

`input text` is ASCII-only and **appends at cursor**. For anything
non-ASCII (Greek names/messages) or long text:

1. `clipboard_set(text)` — writes text via ssh to Termux
   (`ssh -p 8022 u0_a357@100.84.31.85`, `cat > .clip.txt` then
   `termux-clipboard-set "$(cat .clip.txt)"`). Override host with
   `LI_SSH`.
2. Tap composer → `input keyevent 279` (PASTE).
3. **Verify the field text before tapping Send** — alert daemons have
   been observed overwriting the phone clipboard mid-send (a
   `sidecar-relogin failed` alert landed in the composer once). The
   script auto-clears (`MOVE_HOME` + 90×`FORWARD_DEL` in one adb call)
   and repastes once on mismatch; on second mismatch it aborts
   (`NOT SENT`).

## Safety rules (learned live)

- **Never hijack an active session.** `focus_state()` classifies
  focus: `linkedin` → navigate; `idle` (launcher/systemui) → safe to
  relaunch; `busy` (Chrome/Slack/IG/NotificationShade/any user app) or
  `locked` (keyguard/CoverHome) → `BusyError` → `watch` prints SKIP and
  moves on. Cron polls simply miss busy windows — that is correct.
- App lands on unpredictable surfaces after cold start
  (`WebViewerActivity` deep links, notification intents). `ensure_search`
  loops ≤6: known surfaces → act; unknown LinkedIn surface → BACK;
  idle → monkey relaunch; busy/locked → abort.
- uiautomator `text=` attributes TRUNCATE long messages in the
  `phone_ui.py dump` text view — parse the raw XML (`cat
  /sdcard/_ui.xml`) for full bodies; attribute quoting is `"` there.
- Multiple adb devices may be attached (an `emulator-5554` offline
  entry exists) — the script auto-picks the `100.*` tailnet serial;
  override with `ADB_SERIAL`.
- Chrome-on-phone CDP (`phone_cdp.py`) is a DIFFERENT lane — the phone's
  Chrome LinkedIn session was logged out (login page open). Don't
  confuse the two; the app holds the session.

## When to use which lane

| Situation | Lane |
|---|---|
| Sidecar healthy, no 429 | `linkedin-messaging-ops` REST endpoints |
| Sidecar circuit-open / relogin failed / MCP 429 | **this skill** (phone app) |
| Need connection requests (not DMs) | `linkedin-connect-ops` (:9229 debug Chrome) |
| Scheduled/precise deferred reply | n8n `linkedin-dm-deferred-reply` webhook |

Posting content still goes through SocialAuto pipelines — this lane is
for DMs/reads only, same exception class as phone-ADB engagement acts.
