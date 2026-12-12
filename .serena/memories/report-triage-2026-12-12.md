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

1. fsbridge mounts poisoned (converse skipped heal 2x in ops-verification):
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

## Post-triage action (13:05Z)

- Stuck post 339c8d68 (ledger's archive-or-rewrite owner item): REWRITTEN +
  REQUEUED. Dropped the fabricated 'EUR 2,800 client' claim + its media-heal
  slide (claim baked into the image). New copy uses approved canon (EUR 800/mo
  documented case, fabrication_scan clean), new branded slide composed via
  compose_branded_slide + save_uploaded_media (asset 7845e84b). Status
  suppressed->scheduled, target skipped->pending.

## Standing patterns confirmed

- "account down" in brief = live probe, not DB status — verify social_accounts
  before treating as real.
- Guarded skips are the dedup/fabrication gates working — count them as signal
  on generation quality, not publish health.
- Owner policy: EVERY post must carry >=1 media (publishing.py rules required=True
  for all platforms) — text-only requeues will be refused. A media-heal asset's
  alt/prompt can carry the same fabricated claim as the copy; repoint, don't keep.
## Serena git sync

The memory file was committed in the canonical WSL checkout and carried through PR #3702 (`serena/report-triage-sync-20261212`) together with the queued memory-only meta-brain writeback commits. No runtime code changed.
