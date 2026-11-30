# TikTok engagement ops

Feed likes/comments/follows + search-driven niche engagement on the
Galaxy S22+ TikTok app (com.zhiliaoapp.musically, @cloudless.gr "Cloudless
| Managed Cloud") over ADB/uiautomator2.

Use when: growing the TikTok brand account, engaging Greek SMB /
cloud / AI-for-business content, or running persona-targeted passes.
Publishing rules live in `tiktok-content-ops`; API/token ops in
`tiktok-api-ops` (note: the Content Posting API has NO like/comment/
follow endpoints for other users' videos — engagement is phone-only).

## Why TikTok (strategy, researched 2026-11-30)

- **FYP is interest-graph, not follower-based** — a 21-follower
  account's sharp video can out-reach big accounts; cold start works.
- **Watch time > all; saves/shares outweigh likes** as distribution
  signals — engineer "send to your accountant/partner" moments.
- **TikTok is a search engine** — same keyword in title + spoken in
  first seconds + on-screen text + caption covers FYP AND search.
  Mine autocomplete + Creator Search Insights for
  high-demand/low-supply gaps.
- **Cadence 2–5 videos/week** — biggest historical view lift was
  going 1 → 2–5/wk; batch-film monthly.
- **B2B reality** — top-of-funnel only: awareness → profile visit →
  site/audit booking. Measure profile visits + site clicks, not
  followers. 60s+ explainers (matches the ≥60s publish rule).
- Small accounts got harder (avg views/post for 1k–5k followers
  fell 860→350 in 2024–25 data) — consistency + niche precision,
  not one viral hit.

## Verified UI facts (live 2026-11-30, One UI / TikTok current build)

- Video action rail descs: `Like video. N likes` (liked state adds
  text `Video liked`), `Read or add comments. N comments`,
  `Add or remove this video from Favorites.`, `Share video. N shares`.
- **Comment submit = rightmost keyboard-toolbar icon** (~x973,y1265,
  bounds ~[900,1220][1046,1310]). KEYCODE_ENTER inserts a newline —
  it does NOT post. Success = field resets to `Add comment...` and
  the comment count increments.
- Search: bottom-nav `Search` → type → tap the `Search` button at the
  top-right of the field row → results grid (tabs Top/Videos/Users/
  Photos/Sounds/LIVE). Open a video by tapping its thumbnail — left
  column center ~x273, rows step ~1085px from y~885.
- Follow: `Follow <name>` desc on result-card headers / profile
  header; success = `Following` + `Message` on the profile.
- Profile open: tap `<name> profile` desc.
- Feed markers: `For You`, `Following`, `Home`, `Friends`, `Create`,
  `Inbox`, `Profile`, `Search`.

## Script

`scripts/tiktok_phone_engage.py` — mirror of
`threads_phone_engage.py`: `--likes N --comments N --follows N
[--search "query"] [--comment-text "..."] [--dry] [--max-seconds 600]`.
Same u2-agent self-heal preflight. Run with
`~/.venv-igreset/bin/python`. `--search` drives the search→results→
video flow; without it the driver scrolls the For You feed.

First live-verify descs on a new build (same caveat as IG/Threads).

## Niche seeds (verified live 2026-11-30)

- `τεχνητή νοημοσύνη` (Greek AI) — surfaces Greek AI creators:
  `sakispk` (Sakis Papakonstantinou, ~80K likes),
  Yiannis Χρυσοβιτσιώτης, Panos Kountanis.
- `cloud computing` — mostly generic/low-view dev content; thin
  SMB-fit. Prefer Greek queries (`τεχνητή νοημοσύνη`,
  `επιχειρήσεις`, `τεχνολογία`) for persona density.

## Ops gotchas

- **ADB serial churns**: wireless debugging rebinds a random port —
  rediscover via Windows `adb.exe mdns services` or the known ports
  (`:40825` seen 2026-11-30). `PHONE_SERIAL` env / `--serial`.
  The `phone-adb-watch` cron mirrors endpoints; direct-connect the
  last-known port works when mDNS is empty.
- **uiautomator2 wedge**: `AccessibilityServiceAlreadyRegisteredError`
  means a stale UiAutomation session — `am force-stop
  com.github.uiautomator` + kill local `adb shell uiautomator dump`
  zombies, then reconnect (the script's preflight does the agent
  side; the zombie-kill is manual).
- `send_keys(clear=True)` can fail with AdbBroadcastError — clear via
  the `Clear search field` affordance instead.
- Phone contention: other phone lanes (LinkedIn, banking, crons)
  steal foreground mid-run — check `app_current()` and re-foreground
  TikTok; pause offending crons with the `# PAUSED-ENGAGE` pattern.
- `tt_profile_link.py` cron (*/20) opens TikTok too — pause during
  engagement sessions, restore after.
- Comments must be genuine and per-post — generic praise is
  spam-flag bait. The verified submit path (keyboard-toolbar icon)
  is fragile across builds — re-verify on first run after an app
  update.
