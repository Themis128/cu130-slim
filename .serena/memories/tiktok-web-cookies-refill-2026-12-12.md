# TikTok web cookies refill (2026-12-12)

`social_accounts.meta_data->'tiktok_web_cookies'` was EMPTY on the cloudless.gr
tiktok row — the yt-dlp analytics scrape in `sync_tiktok_account`
(analytics_sync.py ~L3081) silently skipped, and `sidecar-session.py restore`
had nothing to re-inject.

Nothing in the repo WRITES the key: `tiktok_qr_watch.py` only injects into the
sidecar (:9224), `tiktok-reconnect.py` only READS it. Original population was
apparently a manual QR-extract → DB write.

Fix applied: harvested the cookie dict from the sidecar's persisted session
file `docker exec tiktok-browser-sidecar cat /data/tiktok-session.json`
(`cookies` map, 18 keys: sessionid_ss, sid_tt, sid_guard, uid_tt, msToken,
ttwid, ...) and merged into meta_data via
`meta_data || jsonb_build_object('tiktok_web_cookies', cookies)`.

Verified: `_scrape_tiktok_profile('cloudless.gr', cookies)` returned 29 videos
(matching Dec-7 post_targets ids). The sidecar `/data/tiktok-session.json` is
now the canonical re-harvest source whenever the key goes stale — no QR needed
while the sidecar session is alive.

Caution: the file contains live session cookies — never cat it into logs/chat
and delete any temp copies after use.

## Durable lane armed

`~/scripts/tiktok-cookie-sync.py` (WSL host tier) — daily 04:42 cron under
`flock /tmp/tiktok-cookie-sync.lock`, log `~/logs/tiktok-cookie-sync.log`,
TG #ops alert on logged-out sidecar or failed UPDATE. Idempotent
change-detection upsert; no QR needed while the sidecar session lives.
Not yet registered in ops_watchers — add when the repo-durable copy lands
(candidate home: `.devin/skills/tiktok-console-ops/scripts/`).
