# Human gates status — 2026-12-10 ~18:00 UTC

Live re-check of the four external/human gates + watcher-lane health.

## Gate ledger

| Gate | State | Evidence |
|---|---|---|
| LinkedIn Matched Audiences (identity vetting) | PENDING — no replies | Gmail: only case submission confirmations (Dec 9): CAS-12610168-B9D2K5, CAS-12610212-Y3D9F1, CAS-12610269-F6N2G0, CAS-12610427-K1G2P9 + older CAS-12515147-Z9F1G9. Needs owner ΓΕΜΗ certificate when LinkedIn asks. |
| Meta App Review verdict | PENDING — no verdict email | Still inside ≤20d window (submitted ~Dec 9-10). Verdict also lands by email — gmail is the reliable lane. |
| Viber / Rakuten commercial app | PENDING — HITS:0 | viber_watch.log continues zero hits; watch cron */30 armed. |
| GBP video verification | PENDING-VIDEO — owner must film | gbp-verify-watch STATE=unreachable since Dec 8 was a DEAD LANE, now fixed (see below). Probe reads `STATE=pending-video` — wizard still at video step. |

## Watcher-lane repairs this pass

- **GBP lane un-blinded**: phone Chrome devtools socket (`localabstract:chrome_devtools_remote`) was down → re-established `adb forward tcp:19333` + probe returns `STATE=pending-video`. Watch script self-establishes the forward each run; lane healthy now.
- **Meta app-review-watch degraded**: cdp_down/session_lost/unknown since the evening churn. Root cause = debug Chrome (:9229, headless Chrome/159 on Windows host) in a flap loop — `cdp-debug-watch.py` logs repeated unhealthy→restart→recovered cycles. Endpoint intermittently answers `/json/version` then times out on `/json`. Watcher self-recovers on ok windows (cron `37 */2`); email remains the verdict backstop.
- **post-outcome-watch**: psql timeouts were WSL-boot/deploy churn collateral; manual probe = 3s healthy, self-recovers next */5 run.

## Bonus: LinkedIn scope grants landed

`li-grant-watch` recorded **postAnalytics + profileAnalytics scopes LIVE** — new product grants since last check.

## Infra note

WSL VM restarted ~17:09 UTC (60-container wave, classified WSL-BOOT by mass-restart-watch — classifier fix verified live twice today: WSL-BOOT + DEPLOY-WAVE both tail-suppressed correctly).

## New automation armed

`~/scripts/wip-snapshot-watch.py` (cron */10) — `git stash create` snapshots of dirty tracked state under `refs/wip-snapshots/<repo>/<ts>`, gc-proof, tree-hash deduped, 50/repo cap. Closes the ACTIVE-WRITE gap that let the 16:51 UTC `reset --hard` destroy ~15 newsletter-ops files (recovered same session via rebase-autostash unreachable commit `0a5ba210`).
