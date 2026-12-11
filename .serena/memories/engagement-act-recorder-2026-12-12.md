# Phone/PWA engagement act recorder — LIVE 2026-12-12

## What exists now
- `.devin/skills/engagement-ops/scripts/engagement_act_recorder.py` (+ .cursor mirror) — parses lane act lines (`like: @author`, `follow: @author`, `like -> OK`, `comment -> OK`) from stdin and INSERTs into `engagement_actions` (status='acted', meta source=phone-pwa-lane, lane tagged). Uses `docker exec social-postgres psql` stdin — gen_random_uuid() for id, created_at/acted_at set explicitly (neither column has DB defaults). Never fails the caller — always exits 0. `--dry` previews. Wired into every active phone/PWA pass wrapper: fb, ig, threads PWA+phone-fallback, tiktok PWA+phone.
- Wired into the pass wrappers (both .devin AND .cursor mirrors — separate copies, NOT hardlinks): threads_pwa_engage_pass.sh, threads_engage_pass.sh, tiktok_pwa_engage_pass.sh, tiktok_engage_pass.sh, ig_engage_pass.sh, fb_engage_pass.sh. Each wrapper pipes the awk log-slice since "pass start" through the recorder post-pass.
- CRLF trap: files written through Windows UNC paths (\\wsl.localhost) get \r line endings — bash scripts must be `sed -i 's/\r$//'` fixed after any Windows-side write.

## FB lane RE-ENABLED (owner directive 2026-12-12)
"we must add TikTok and Threads and FB to the equation" — supersedes the 2026-12-09 owner revert (PR #3347). New lane:
- `.devin/skills/facebook-engagement/scripts/fb_engage_pass.sh` (+mirror) — flock-guarded, serial autodetect, STRICTLY likes-only (`--comments 0` hardwired, preserving the PR #3347 compliance design: comments stay off until per-post grounded).
- Registered in ~/scripts/engagement_daily_vary.py and committed to home-ops main (`411da7c`) as `fb-engage-pass` (1x/day, window 8-22, minute 53). ~/scripts and ~/home-ops/scripts are separate same-content copies, not hardlinks.
- Crontab entry added: `53 * * * * engagement_daily_vary.py fb-engage-pass`.
- Battle-tested dry pass 2026-12-12 01:16: rc=0, `{"likes": 4, "comments": 0, "posts_seen": 4}` — phone lane works end-to-end.

## Brain steering
company_brain doc `engagement-equation-update-2026-12-12` supersedes the deprioritization in engagement-audit-2026-12-12: threads/tiktok/fb are IN the equation, X stays publish-only, LinkedIn still the engine.

## Still open
- Threads engine lane still missing (no ingest task, comment-only Graph actor) — phone/PWA lane is the acting surface.
- TikTok phone pass rc=4 search-no-results bug (2026-12-11) — unassessed.
- act timestamps reflect recording time, not act time — acceptable approximation.
