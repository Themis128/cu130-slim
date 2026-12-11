# Ledger sweep — all open items triaged with live evidence (2026-12-12 ~01:30 EET, interactive Devin)

Fresh watcher/state evidence for every open `mem:meta-brain-ledger` item.

## ACTIONABLE

- **reporting-estate-orchestration** — first verification pass found a real
  incident: `celery-beat` was DOWN in the ~01:00-01:20 EET window
  (beat-health-watch FAIL 3x: inspect failed / no 'Sending due task' /
  cannot list /var/lib/celerybeat). Container came back under the
  recreate-race hash name `1deb3265f8f5_celery-beat`; renamed to
  `celery-beat` — watcher target healed, dispatching again (68 due-tasks
  in 5min). The 01:05 devapps-sync / 01:10 export / 01:20 insights /
  01:30 channel-actions pass was DROPPED by `expires: 3300` — next full
  datalake pass 07:05, still lands before the 07:45 exec digest (which
  reads DB directly anyway). report-delivery-watch healthy (20:45 rc=0).

## WAITING — watchers verified alive

- **viber-commercial-followup** — viber_watch sees the thank-you mail;
  awaiting Rakuten commercial reply. Money gate stands.
- **meta-app-review-verdict** — DOM verdict watcher baseline `in_review`
  recorded 00:38 (state.json). Pre-submit counter watcher shows
  intermittent `cdp_down` lines — candidate for control-plane retirement
  as already recommended.
- **li-matched-audiences** — li_grant_watch + li_product_watch alive, no
  transitions; ΓΕΜΗ owner gate stands.
- **meta-2859015-escalation** — meta_reply_watch `scanned=5 new=0`;
  meta-infra-retry daily lane unchanged.
- **meta-id-scan-upload** (done-pending-review) — awaiting Meta ID verdict;
  approval feeds the 2859015 hypothesis + possibly unlocks the cloudlessgr
  demotion option.

## HUMAN-GATES — surfaced, owner action pending

- **gbp-video-verification** — watcher STATE=pending-video 22:37Z; wizard
  staged at record step. OWNER: tap "Start recording" in the GBP phone
  tab before it dies (re-stage ~30s via gbp_fill.py+gbp_next.py+gbp_next2.py).
- **winhello-passkeys** — unchanged; owner options (a) cloudlessgr CDP
  login once → programmatic passkey enroll, or (b) demote as BM admin.

## NEW FINDING (for brain to verify, not assumed)

- `report-watch.py` (failures-inside-reports watcher) appears DORMANT:
  log untouched since Dec 5, cron log since Nov 11. report-delivery-watch
  is the live missing-report lane; decide retire vs repair rather than
  leave ambiguous.

## Infrastructure

- SerenaMemSync: 2 passes OK (manual drift=4 @23:16Z, scheduled drift=3
  @23:18Z) — caught concurrent WSL-side agent writes incl. a
  `meta-brain-ledger` conflict resolved wsl-newer; content verified
  intact both sides post-sync. schtasks firing on schedule.
