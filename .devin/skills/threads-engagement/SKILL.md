## Lane priority (owner directive 2026-12-10)

**The Windows 11 Threads PWA is first in line for engagement acts; the
Android phone app is secondary/fallback.** Contrary to the earlier fleet
note, the Threads PWA DOES expose the full page DOM to UIA — verified
2026-12-09: the nav rail, composer and buttons are all readable and
clickable through `win_uia.py` on the OFFICE host. Prefer the PWA lane
whenever the PC is up; fall back to phone-ADB (`threads_phone_engage.py`)
for acts the PWA cannot perform, and always keep the business-account
gate (`verify_business_account`) active on the phone lane.

# Threads engagement ops

Feed likes/replies/reposts + niche follows on the Galaxy S22+ Threads
app (com.instagram.barcelona) over ADB/uiautomator2 — the only
permitted lane for Meta engagement (mobile apps ONLY, owner directive
2026-11-29; never browsers/Graph/sidecars).

Use when: growing @cloudless.gr Threads, replying inside niche
conversations, or following Greek SMB / cloud / AI-for-business
accounts. IG-side mechanics live in `instagram-engagement`; account
switching in `ig-account-switch-ops` (Threads shares the IG account
switcher — long-press Profile tab).

## PWA lane (FIRST IN LINE — driver live + battle-tested 2026-12-10)

`scripts/threads_pwa_engage.py` — runs ON Windows against the Win11
Threads PWA (`Instagram.ThreadsanInstagramapp_j6x8nmkwhnr18!App`),
deployed copy `C:\Users\tbaltzakis\devin-scripts\threads_pwa_engage.py`.
Verified live: full feed DOM through UIA — nav rail, composer, per-post
`Like N`/`Reply N`/`Repost N`/`Share` buttons with counts, `Follow`
buttons beside non-followed avatars, search surface with Top/Recent/
Profiles tabs. Battle test 2026-12-10 ~01:40 EET: niche query
"AI automation for small business" → real like landed on
@iamangelabee's Business Threads post (verified visually — filled red
heart, count 2).

`scripts/threads_pwa_engage_pass.sh` — the cron wrapper that EXPRESSES
the lane priority: PWA pass first, falls back to
`threads_engage_pass.sh` (phone) only when the PWA is unreachable
(exit 2 — PC off/asleep). flock-guarded, TG #ops alert deduped 20h,
same hidden-console invocation as the tiktok PWA lane. Registered in
the host crontab through `engagement_daily_vary.py` (the
`threads-engage-pass` target points here).

Facts and hazards:

- Author resolution excludes the nav rail by position (x<100) AND name
  — nav labels are plain alphanumeric words that otherwise match the
  author regex (first dry run caught `Notifications` as an "author").
- Own posts are never liked/followed (author == cloudless.gr skipped).
- Like verification compares before/after counts at the same position;
  the deck can reflow making verification "uncertain" — the act itself
  still lands (visual confirmation in the battle test).
- **Replies are gated OFF in the wrapper** (`THREADS_PWA_REPLIES:-0`)
  until the reply-composer surface is verified in a supervised daytime
  pass — the strategy is reply-first but a mistyped reply is worse
  than none. Enable per-pass with `THREADS_PWA_REPLIES` +
  `THREADS_PWA_REPLY_TEXTS` once verified.
- Identity gate: refuses (exit 7) when the cloudless.gr deck identity
  is not visible — logged-out or wrong-account states never act.
- Blank-renderer autoheal (2026-12-12): the Threads React surface can
  die before the nav/feed DOM ever reaches UIA while the window title
  still says `Home • Threads` (the exit-7 false trail). Online research
  points at stuck renderer state, stale site data, or profile extensions;
  on this host a dedicated-process relaunch restored the full feed and
  the cloudless.gr identity without clearing cookies or re-login, and an
  extension-free relaunch also worked. A later blank-PWA report matched
  the documented Edge/Chromium stale-service-worker/first-paint class
  where a hard refresh can recover, so the driver now sends one Ctrl+Shift+R forced refresh first (Edge hard-refresh shortcut; it bypasses HTTP cache and the active service worker for that navigation).
  If the feed DOM is still absent it restarts the PWA normally, then
  retries with `--disable-extensions` ONLY when that browser process owns
  no non-Threads windows; shared browser processes are never killed. The
  restart path checks process exit with `GetExitCodeProcess` because an
  open Windows process HANDLE can outlive the terminated process.
  Windows it launched/restarted are closed again after the pass so
  normal Edge use does not inherit the no-extensions flag.
- UIA clicks move the real cursor — idle hours only, never concurrent
  with the phone lane.

## Why Threads (strategy, researched 2026-11-30)

- **Replies are the #1 ranking signal** — reply-first beats
  post-first; ~10 thoughtful replies/day inside active conversations.
- **For You feed pushes newcomers** — follower count barely matters;
  fresh accounts get real non-follower reach (unlike IG cold start).
- **One topic tag per post** — multi-word OK (`cloud computing`,
  `AI automation`, `small business`); tagged posts get more views.
  Never hashtag-stack.
- **Cadence 3–5 posts/day** — text-first, 3–10 min/post.
- **Voice split** — practitioner voice (founder/engineer) drives
  reach; brand account replies, reposts, converts.
- Measure replies/post + profile visits + DMs, not followers.

## Verified UI facts (live 2026-11-30, One UI / Threads current build)

- Post action rail descs: `Like`, `Reply`, `Repost`, `Share`,
  counts suffix them (`Like 18`, `Reply 13`, `Repost 1`). Liked
  state shows `Unlike N`.
- Reply → composer titled `Reply to <user>` (EditText
  `permalink_inline_composer`) → `Post` button → success shows
  `Posted`.
- Repost → `Repost options` sheet → `Repost only` row (or `Quote`).
- **Profile posts have NO action rail** — tapping a profile post or
  its timestamp opens the reply composer directly. Reposts/likes on
  others' posts only work from feed surfaces.
- **Search returns ACCOUNTS ONLY** on mobile — no post results.
  Niche targeting = search → open profile → Follow, then engage
  inside that account's posts via feed/profile.
- Follow button lives on the profile header; its bounds SHIFT after
  scroll — re-dump before tapping (two missed taps observed).
- Follow success shows `Following` + a `Dismiss action to hide
  user.` snackbar — dismiss it before continuing.
- Ads carry the same action rail — skip rows containing `Ad`.
- Feed markers: `For you`, `Following`, `Feed`, `Search`, `Profile`.

## Script

`scripts/threads_phone_engage.py` — mirror of `ig_phone_engage.py`:
`--likes N --replies N --reposts N --follows N [--dry]
[--max-seconds 600] [--reply-text "..."]`. Same u2-agent self-heal
preflight. Run with `~/.venv-igreset/bin/python`.

First live-verify descs on a new build (same caveat as IG script).

## Niche seed accounts (verified live 2026-11-30)

Greek AI-for-business cluster (thin but real niche density):

- `myaisolutions.gr` — "AI για Επιχειρήσεις", B2B AI ecosystem posts
- `iwant2help_training` — "Zoho & AI για επιχειρήσεις"
- `vagelisbeskos` — "Video Marketing για Επιχειρήσεις"
- `epixirisis_com`, `oik_epixeiriseis.vasilis.nasto`,
  `kolonakiakinhta_ae` — Greek business accounts (search `επιχειρήσεις`)

Cloud/devops search (`cloud computing`, `devops cloud`) returns mostly
INACTIVE accounts ("No threads yet", <5 followers) — deprioritize
that lane; the active conversations are big-tech threads (claudeai,
github, forbes) + the Greek AI-for-business cluster above.

## Ops gotchas

- **ADB serial churns**: wireless debugging rebinds a random port.
  Rediscover via Windows `adb.exe mdns services` →
  `_adb-tls-connect._tcp` entry, then `adb connect <ip:port>`.
  Pass `--serial` or `PHONE_SERIAL` env. The `phone-adb-watch`
  cron mirrors Windows-visible endpoints into Linux adb.
- Phone contention: `tt_profile_link.py` cron (*/20) and other
  phone lanes hijack focus mid-run. Pause the offender in crontab
  for the session, restore after (`# PAUSED-ENGAGE` prefix pattern).
- u2 agent collisions: never run two u2 connects in parallel;
  force-stop `com.github.uiautomator` between batches.
- The phone may be IN USE (calls, banking) — check
  `dumpsys window | grep mCurrentFocus` before driving; back out
  immediately if a call/launcher is foreground.
- Reply text must be genuine and per-post — generic praise is
  spam-flag bait. Pace ≥30s between replies, 15–35s between follows.

## Scheduled passes (added 2026-12-10)

`scripts/threads_engage_pass.sh` wraps `threads_phone_engage.py` for
cron: flock `/tmp/threads-engage-pass.lock`, serial auto-detect, TG
#ops alert deduped 20h. Host crontab 1×/day. Meta engagement stays
phone-ADB — most Windows Meta PWAs expose only browser chrome to UIA — the Threads PWA is the verified exception (full page DOM, 2026-12-09)
(no page DOM), verified 2026-12-10. Env knobs: `THREADS_SERIAL`,
`THREADS_ENGAGE_LIKES/_REPLIES/_DRY`, `THREADS_ENGAGE_MAX_SECONDS`.
