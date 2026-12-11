# Funnel stage floor + ceremonial-gate fix (2026-12-10, PR #3521)

END STATE: #3509 (engagement sync) MERGED 2026-12-10 20:18 UTC after the
coverage-test push fixed the 99.0% gate; deploy rides the fleet's
pr-land-watch (master checkout already carries the squash 55fb4b5de).
The stage-floor work was rebuilt onto master post-squash via cherry-pick
(original branch had pre-squash commits + a merge — cherry-picking the two
real commits 223eab2eb+432931752 onto origin/master applied CLEAN) and
force-pushed back to feat/funnel-stage-floor → PR #3521 — MERGED
2026-12-10 ~20:40 UTC (test+integration+ruff green in ~9min, coverage
gate passed; the new floor/lane code was fully test-covered). BOTH fixes
are now on master; deployment rides pr-land-watch once the concurrently
active fleet lane's fresh tracked edits age out of the 30-min auto-unblock
window (watcher correctly yielded to a live session).

Follow-up to `funnel-engagement-sync-2026-12-10` — the two findings from that
review are now FIXED, not just noted.

## Fix 1: `_bump_stage` dead code — floor semantics in `_derive_stage`

The bump accumulator is now honored as a FLOOR within the non-terminal
progression (`audience → lead_new → lead_nurtured → engaged → audit_done →
proposal_sent`). Design decisions:
- Terminal floors (won/lost bumps) are IGNORED — won/lost truth comes from
  hard signals only (espo opp stage, project rows, email status). Every
  existing terminal bump is already covered by a hard signal, so nothing is
  lost.
- The accumulator never persists across rebuild passes (persons are rebuilt
  from scratch), so a floor can't go stale.
- The one production-relevant effect: Espo leads in non-new statuses
  ("In Process", "Converted", "Assigned"...) now derive lead_nurtured instead
  of lead_new — they leave the first-touch drip cohort, which is correct
  because the CRM is actively working them. Watch nurture_unenrolled: these
  leads often have no local Lead row → they enter the nurture_enroll cohort
  (approval-gated, enrollment creates the Lead rows).
- The redundant `is_conn` bump in the candidate fold was REMOVED: slug-derived
  lead_new already covers reachable connections, and display-name-only
  connections are not reachable (test-pinned).
- Tests pin: floor raises base, floor never lowers, terminal floor ignored,
  terminal hard signal dominates, espo "In Process" → nurtured, "New" → lead_new.

## Fix 2: the linkedin_only human_gate was alert fatigue — replaced

Diagnosis from live data: decisions alternated done/expired DAILY (Dec 3-9).
The owner WAS responding (telegram:7017840434 approvals) — delivery works.
But approving dispatched NOTHING (`{"mode": "acknowledged"}` — human_gate has
no dispatcher in `_DISPATCHERS`), the underlying cohort never changed, and
the brain re-proposed every day. "superseded by a newer sweep" is the expiry
mechanism — self-cleaning, not a bug.

The instruction ("no automated send exists") was STALE: the automated invite
lane `linkedin_invite_outreach.send_profile_invites` (daily rotating-hour
beat) drains exactly this cohort at platform-safe pace — 10 stamps Dec 9,
5 Dec 10, ~179 leads ≈ 3-4 weeks to drain. Healthy.

New design in funnel_brain.py:
- SENSE counts `linkedin_invite_at` stamps in a 7d window into
  `FunnelSnapshot.lane_activity["linkedin_invites_7d"]` (ISO-string
  lexicographic compare — exact because stamps share one format).
- PLAN: lane active → SILENT (no decision — there is no human action to
  take). Lane stalled (0 stamps in 7d while cohort non-empty) → `escalate`
  with instruction pointing at the lane (beat delivery, sidecar session,
  daily budget), not manual follow-up the button can't perform.
- proposal_stuck/audit_stuck human_gates are CORRECT as ceremonial — the
  human action there is genuinely external.

## Coverage-gate lesson (important for this repo)

CI `test` job enforces a blended 99.0% line / 95.3% branch coverage gate —
displayed percentages ROUND ("99.00%" can still fail a strict float compare).
PR #3509 initially failed it by a hair: five uncovered skip branches in the
new folds (blank candidate handles, out-of-order first-seen, digit-less WA
senders, own-name inbox senders, whitespace thread ids). Fixed with targeted
tests in test_funnel_state_cov.py (commit d7668655c). When adding fold/scan
code here, write the skip-branch tests in the same pass — the positional
`_collect_results` mock feeders in test_funnel_brain_cov.py AND
test_funnel_edge_coverage.py are duplicated; ANY new collect() query must be
inserted in BOTH feeders at the exact query-order position.

## Branch/checkout hazard encountered

The shared ~/cu130-slim checkout got branch-switched underneath the session
by the parallel automation fleet mid-work. Use `git worktree` for anything
long-lived (pr-landing-ops pattern) — /tmp/esync and /tmp/funnel-stage-floor
were the worktrees this round.

## Ops incident during this session: pr-land-watch died mid-pass (2026-12-10 ~20:19 UTC)

The 20:07 UTC cron pass landed #3515→#3511 (backlog), then died silently —
no python process, no flock holder, state.json last written BEFORE the pass,
and `.deploy.lock` left behind (self-heals at 1h age per deploy_lock_free()).
Likely host RAM pressure (11GB WSL guest, 8GB used + heavy compose builds)
or a vsock flap; no OOM evidence in accessible logs. Design consequences:
- state.json only writes at pass end → the next pass RE-LANDS already-landed
  PRs (idempotent but rebuilds are expensive — browser-novnc build alone was
  11 min). Per-PR state checkpointing would bound the waste.
- cron `7-59/15` cadence self-heals: next pass resumes the backlog; #3509's
  funnel sync rides whichever master tip the checkout carries.

## End-to-end production verification (2026-12-10 ~20:45 UTC, pre-deploy)

Ran the full merged rebuild logic read-only against prod (espo + postgres
folds, host venv → 127.0.0.1:5433). Results:
- espo: 729 leads, 0 opps, 4 contacts collected cleanly
- TOTAL projection: 1202 persons (vs 789 live) — 413 genuinely new persons
  (linkedin candidates, thread-keyed dm-unknown senders, other-platform
  handles) — zero errors on real data shapes
- Floor fix effect PRECISELY bounded: exactly 7 espo leads status "In Process"
  move lead_new → lead_nurtured. No flood, no nurture_unenrolled spike risk.
- Stage distribution sane: 936 lead_new / 139 audience / 89 engaged /
  29 nurtured / 2 lost (dead espo) / rest audit+proposal
- Rebuild write path is upsert with meta_data merge (lane stamps survive)
  and stage_entered_at dwell preservation — verified in code.

Deploy still rides pr-land-watch; concurrent fleet lane edits age out of the
30-min auto-unblock window ~21:09 UTC, cron passes at :07/:22/:37/:52.
