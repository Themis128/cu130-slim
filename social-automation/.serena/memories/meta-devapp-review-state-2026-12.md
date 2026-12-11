# Meta dev-app review — cloudless.gr SocialAuto (Dec 2026)

App `1936126137016578`, submission `2047300442565813`, BM `1558125105019725`.
Console: `https://developers.facebook.com/apps/1936126137016578/...` in Windows debug Chrome (`chrome-debug-profile`, CDP `localhost:9229`, all ws connects need `suppress_origin=True`). Helper scripts in `C:\Users\tbaltzakis\devin-scripts\`.

## Sole blocker
`instagram_business_manage_comments` test counter **0/1**. Everything else committed: Verification/App settings/Data handling/Reviewer instructions green; 21/22 perms on Edit; comments wizard description (598 chars, live post link + tester steps), screencast, agreement, prereqs, tech-provider questions all saved.

## What exercises the scope
GET `/{media}/comments` calls (~40 logged) likely only hit `instagram_business_basic`. Scope-exercising **mutations** logged ~21:00 EET 2026-12-09: `POST /{media_id}/comments` x2 (ids `18138713980675048`, `18109560302563853`), `POST /{comment_id}?hide=true`, `DELETE /{comment_id}` — all `{"success":true}`. Sibling mutation scope `instagram_business_manage_messages` shows 28k attributed calls → mutations register, batched up to 24h (until ~21:00 EET 2026-12-10). Token: `devin-scripts\igt.txt` (cloudless.gr business_login row `42a4fdad-4e81-43fe-84bb-966066a0169c`).

## Automated flip→submit chain (battle-tested 22:06 EET)
- `meta_final_watch.sh` — 15-min poll loop, `final_watch.log`. On flip runs finish chain (up to 4 attempts), TG #ops alert via `docker exec social-api python -c "from app.services.slack_notifications import send_telegram_alert; ..."`.
- `meta_flip_check.py` — exit 0 flipped / 1 pending / 2 session dead.
- `meta_finish_chain.py` — fresh tab → submissions wizard → "Go to allowed usage" → inner-scroller mount → comments "Get started" → wizard-walk → Submit. Log `finish_chain.log`, shots `fc_*.png`. Exit 0 submitted / 3 safe stop / 4 verify.

## CDP gotchas learned in battle testing
- `find_btn` MUST filter candidates by `elementFromPoint` at center — background list buttons behind the modal otherwise eat clicks.
- Wizard modal marker = ONLY the title `"Tell us why you're requesting"`; checklist labels ("Ensure you have performed required API test calls" etc) also appear on the list page — do NOT use them as markers.
- `has()` must quote markers via `json.dumps` (apostrophes break `includes('…')`).
- Wizard scrolls in inner DIV (`x6s0dn4` classes), `window.scrollBy` is a no-op — set `scroller.scrollTop`.
- Full `body.innerText` evals can hang the renderer — use targeted `includes()` probes; spawn a fresh tab per run (old tabs wedge), close it on exit.
- Disabled "Submit for review" must never be clicked — check enabled state (`aria-disabled`).

## Session / auth
- Dev-console session restored 2026-12-09 via *Try another way → Backup code* (`META_BACKUP_CODES`; one consumed, 4 remain). `META_TOTP_SECRET*` seeds are STALE — do not retry.
- Post-login checkpoint `facebook.com/checkpoint/601051028565049` dismissable via its Dismiss button.
- `social.cloudless.gr` verified publicly reachable (no Access bypass needed at submit).

## On flip
Chain auto-submits. After approval: delete `reviewer@cloudless.gr` test account.
