# Daily report triage — 2026-12-12

## Verdicts (verified live vs report claims)

- Estate check: BEAT/WORKERS/DELIVERY all OK; SERENA size-diff=1 (self-reconcile band).
- Morning brief "1 account down, 1 awaiting review": NOT REAL — social_accounts
  shows 0 non-active rows, 0 failed post_targets in 36h. Transient probe blip at
  05:45Z generation; ops-health 08:45Z confirmed 0 anomalies.
- Ops health: 0 failed, 0 stale locks; all 36 guarded skips are designed guards
  (dedup, fabrication-gate refusals, supersessions).
- Monetization report: all below gates as expected; IG @cloudless.gr 18 (+1.3/d),
  FB personal 71/500 Stars, LinkedIn personal 883.
- Compose owner watch: WRONG-OWNER celery-beat (12-09) now resolved — celery-beat
  under socialauto-standalone, cu130-slim project only has named dev-celery-beat.

## Findings + dispositions

1. fsbridge mounts poisoned (converge skipped heal 2x in ops-verification):
   NOT a new gate — fsbridge_rebind.py cron (10min) actively healed: 10:40Z
   pass rebound 16/23 suspect mounts, restarted dd-user-distro-proxy, cleaned
   orphans. Converge correctly defers; nightly WSL shutdown + DevOptimizer-WSL-Repair
   remain the durable lanes. No action needed while rebind wins.

2. Threads/report drafts refused for invented stats (~30 suppressed posts/7d):
   ROOT CAUSE FOUND + FIXED — all four emitters (devapp-channel-actions,
   monetization-report, central-brain, strategy-brief) funnel through
   monetization_executor._generate_copy whose prompt lacked the claims rule.
   Added CLAIMS RULE with APPROVED_CLAIMS canon — PR #3698 (fix/gen-claims-rule)
   MERGED. Effect: model now drops undocumented stats at generation instead of
   the gate refusing the finished post.

3. dev-* shadow stack (compose-topology-audit FAIL): FIXED — see
   mem:compose-topology-dev-dup-guard-2026-12-12. Watchdog patched in home-ops
   (1837e39); 12 corpses removed; audit PASS.

## Post-triage action — post 339c8d68 RESOLVED (published)

- Suppressed threads post (fabricated 'EUR 2,800 client' claim baked into both
  copy and the media-heal slide): REWRITTEN + PUBLISHED 11:25Z to threads
  @t_baltzakis — https://www.threads.net/@t_baltzakis/post/18144303565627251
- New media via compose_branded_slide + save_uploaded_media (asset 7845e84b).
- TWO publish-gate lessons: (a) the claims gate scans the FINAL stored text at
  drain time — the content lane rewrote my copy again between update and drain
  and its variant used '€800' symbol form which matches NO APPROVED_CLAIMS
  anchor; anchors are literal-substring whitelists ('eur 800 a month',
  'eur 800/month', '800 a month for a shared server'). (b) On the second
  requeue the lane rewrote again to a passing variant. If repointing copy
  manually, always pin an exact-canon anchor string.
- Open flag for reviewer: target account was personal threads @t_baltzakis
  (pre-wired in post_targets) — standing rule prefers business-facing surfaces
  for cloudless copy; confirm whether devapp-channel-actions should retarget
  threads actions to @cloudless.gr.

## Standing patterns confirmed

- "account down" in brief = live probe, not DB status — verify social_accounts
  before treating as real.
- Guarded skips are the dedup/fabrication gates working — count them as signal
  on generation quality, not publish health.
- Owner policy: EVERY post must carry >=1 media — text-only requeues refused.
  A media-heal asset's alt/prompt can carry the same fabricated claim as the
  copy; repoint, don't keep.