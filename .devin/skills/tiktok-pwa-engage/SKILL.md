---
name: tiktok-pwa-engage
description: >-
  Drive the Windows 11 TikTok PWA (Edge minimal-ui app, tiktok.com,
  logged in as the Cloudless account) from WSL for engagement acts —
  search niche queries, open result videos, like/comment/follow — via
  UIA + SendKeys, no phone foreground contention. Companion lane to
  tiktok-engagement (Galaxy S22+ ADB); use when the phone is busy,
  ADB is down, or a second daily surface is wanted.
---

# tiktok-pwa-engage — Windows TikTok PWA engagement driver

Second engagement surface for @cloudless.gr TikTok. The phone-ADB lane
(`tiktok-engagement` skill) keeps fighting foreground theft from the
minute-level phone cron fleet; the PWA on Windows has none of that
contention and exposes the full DOM through UIA.

## Target

| Item | Value |
|---|---|
| App | TikTok PWA (MS Store `BytedancePte.Ltd.TikTok`, Edge minimal-ui) |
| AppsFolder AppID | `BytedancePte.Ltd.TikTok_6yccndn6064se!App` |
| Window title match | contains `tiktok` (e.g. "Watch trending videos for you \| TikTok") |
| Account | logged in (profile shows @cloudless.gr + owner avatars) |
| Prereqs | Windows Python312 + `uiautomation` (already installed — `devin-scripts/` depends on it) |

## Prereqs / deploy

- `bash .devin/skills/tiktok-pwa-engage/scripts/deploy.sh` copies
  `tt_pwa_engage.py` to `C:\Users\tbaltzakis\devin-scripts\`
  (canonical in-repo; same deployed-vs-canonical convention as
  win-meta-pwa-ops). Requires `/mnt/c` drvfs healthy — on I/O error
  the fsbridge is down; see `wsl-fsbridge-ops`.
- Run from WSL: `source ~/scripts/win-hidden.sh && winps -NoProfile
  -Command "python C:\Users\tbaltzakis\devin-scripts\tt_pwa_engage.py
  --searches 'q1|q2' --likes 3 --comments 1 --follows 1"`
- Python312 must print UTF-8 — the script reconfigures
  stdout/stderr itself (Greek queries crashed on cp1252 before that).

## Verified UI facts (live 2026-12-09/10)

- Search field = `EditControl` named `Search`; type via `SendKeys`,
  submit via the `Search` `ButtonControl` or `{Enter}`.
- Search results are a **masonry grid** — each card has a
  `ButtonControl` named `Watch in full screen` (width > 80px);
  `open_video_result` sorts candidates row-major `(top, left)` and
  clicks index-th.
- Cards lazy-load — after submit, `{PageDown}` until the buttons
  appear (~20s budget in `run_search`).
- Video page rail: `ButtonControl` `Like video N likes` (liked state
  changes name), `Read or add comments N comments`,
  `Share video N shares`. Comments: click comments button → the
  non-`Search` `EditControl` → `SendKeys` text → `{Enter}` posts.
- Follow: author `HyperlinkControl` (top > 500, not `@`-handle,
  not "watch more"/"category") → profile → `Follow`/`Following`
  `ButtonControl`.
- Recovery: profile/video pages lack the `Search` edit — click the
  `For You` `HyperlinkControl` to get back to feed; from results
  views `back_to_results()` does Esc → browser Back → PageDown.
- UIA flake: `GetChildren` can throw COMError (-2146233083) when a
  window vanishes mid-enumeration — `find_window` retries x3.

## Usage

```
tt_pwa_engage.py [--likes N] [--comments N] [--follows N]
    [--searches "q1|q2"] [--comment-texts "c1|c2"]
    [--comment-text "..."] [--dry] [--max-seconds 600]
```

Same pool semantics as `tiktok_phone_engage.py` — pick one query and
one comment text per pass, rotate pools across runs. The script runs
ON Windows so its JSONL lands in `C:\Users\tbaltzakis\logs\
(tiktok-pwa-engage.jsonl)` unless `TIKTOK_PWA_LOG`/`TIKTOK_SUGGESTIONS_LOG`
are set; the WSL-side wrapper log is `~/logs/tiktok-pwa-engage.log`.

## Scheduling (live 2026-12-10)

`scripts/tiktok_pwa_engage_pass.sh` wraps the driver for cron:
flock `/tmp/tiktok-pwa-engage-pass.lock`, same query/comment pools,
hidden-console invocation (`pythonw.exe` + `mcp-hide.pyw` — `timeout`
can't exec the `winps` bash function), logs to
`~/logs/tiktok-pwa-engage.log`, TG #ops alert deduped 20h via
`tg_alert.py`. Host crontab runs it 3×/day at 11:53 / 18:17 / 23:41
(local), offset from the phone lane's 09:23 / 15:41 / 21:07.
Registered in ops control plane as `cron-tiktok-pwa-engage-pass-sh`
(external watcher, freshness via `tiktok-pwa-engage-cron.log`).
Env knobs: `TIKTOK_PWA_LIKES/_COMMENTS/_FOLLOWS`,
`TIKTOK_PWA_MAX_SECONDS`, `TIKTOK_PWA_DRY=1`.

NOTE: the PWA shares the Windows desktop — a pass steals the user's
mouse focus briefly per click; the 11:53/18:17/23:41 slots target
idle hours and `--max-seconds` stays at 420. Do NOT run this lane
and the phone-ADB lane at the same time (double-act spam risk on
one account).

## Gotchas

- **SendKeys syntax is `{Ctrl}a`, NOT `^a`** — caret sequences type
  literally (user saw "^a^v" in the search field). Same for all
  modifiers: `{Ctrl}`, `{Alt}`, `{Shift}`, `{Win}`, `{Enter}`,
  `{BrowserBack}`, `{PageDown}`, `{Esc}`.
- **Own-profile trap**: the profile page's Videos tab also shows
  `Watch in full screen` buttons and a `Videos` tab — `_on_results`
  and `run_search` both exclude surfaces with an `Edit profile`
  button, and the main loop refuses to act there. `For You` is a
  ButtonControl on profile pages (Hyperlink elsewhere) — recovery
  accepts both.
- "no video results" flake: masonry lazy-load — the script now
  scrolls up to ~20s post-search and re-scrolls once on first
  failure before giving up (rc 0 with `videos: 0`).
- Window must exist: `ensure_window` launches via
  `explorer.exe shell:AppsFolder\<AppID>` and waits 60s.
- `uiautomation` coordinate clicks move the real cursor — don't run
  while the user is actively using the machine; there is no
  background-input mode.
- TikTok web markup changes will break Name-based selectors —
  re-verify `Watch in full screen` / `Like video` / `Search` strings
  on first run after a TikTok update.
