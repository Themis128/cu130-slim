# Meta-brain agent-plane architecture (2026-12-12)

Supersedes the lane inventory in `meta-brain-architecture-2026-12-11` — the
in-stack `meta_brain` service description there still holds; this memory
covers the OUT-OF-STACK agent plane that grew around it on 2026-12-11/12.

## The four planes (naming map — qualify which one)

1. **In-stack data-plane supervisor** — `app/services/meta_brain.py`
   (PR #3545/#3547): 30-min Celery MAPE-K loop over funnel projection,
   lanes, watchers, publish queue. Dies with the stack; see
   `docs/meta-brain-supervisor.md`.
2. **The brain** — `.devin/skills/meta-brain-ops` (PR #3546): schtasks
   `MetaBrainTick` (Windows :23) + WSL cron backup (:25), headless Devin
   tick every 2h, cross-lane slot claim, triages `meta-brain-ledger`,
   delegates to subagents, escalates human gates to Telegram.
3. **The senses** — `.devin/skills/notify-brain-ops` (PR #3626):
   deterministic 30-min ingest sweep (WSL cron) polling every notification
   surface (ops_incidents, ntfy topics, Gmail watches, domain-mail watches,
   report-delivery watcher), fingerprint-deduped, routed via the
   ntfy-triage ROUTES table, NEW actionable items staged into the serena
   `meta-brain-ledger` for the brain to triage. `notify_ingest.py` +
   `notify_brain_status.py`. End-to-end verified 2026-12-12: live
   ntfy probe → digest cluster → ledger stage → MetaBrainTick triage→
   close + TG digest. Portability fixes from the same battle test
   (explicit utf-8 IO + stdout reconfigure for cp1252 hosts): PR #3643.
4. **The hands** — skill lanes the brain delegates to. Current roster:
   - `report-orchestration-ops` (#3629): owns the standing ledger item
     `reporting-estate-orchestration`; `report_estate_check.py` verifies
     the report estate per tick; enforces the datalake-source gate (all
     reports draw insights through the cloudless.gr datalake chain).
   - `serena_mem_sync` watcher (#3618): serena store sync + parity verify
     so the C2 memory plane stays consistent across checkouts.
   - `comment-autoreply-ops` (#3636 status tool; #3625 full-auto lane in
     flight): inbound comment replies for LinkedIn/FB/IG with
     dedup/ownership contract vs the gated `social_community` lane
     (#3642 rebuilt, in flight).
   - `inbox-triage-ops` (#3641) + `feat/inbox-intent-triage` (#3628 in
     flight): intent-triage of unread inbound DMs.
   - `phone-engagement-lane-ops` (#3638): phone/PWA engagement lane
     architecture + `engagement_act_recorder.py` contract.
   - `wsl-platform-rescue` + `serena-shell-drive` + `wsl-volume-migration`
     (#3633): host-rescue lanes from the 2026-12-12 WSL incident.
   - `meta-recovery-ops` (#3630): unknown-identifier discovery + Meta
     recovery playbook.

## Data flow

```
notify surfaces ──notify_ingest.py──▶ fingerprint/dedupe ──▶ serena
meta-brain-ledger ◀── staged actionable items                    │
                                                  meta_brain_tick (2h)
                                                  reads ledger, triages,
                                                  delegates to skill lanes,
                                                  writes findings back to
                                                  serena memories (C2 loop),
                                                  TG severity escalation
```

## Rules that still hold

- Ledger (`meta-brain-ledger` serena memory) is brain-owned: agents ADD
  items, never rewrite state — write a dated memory, brain merges.
- Human gates are never hammered — surfaced once per state change with
  the ONE exact owner action.
- In-stack supervisor actuation stays bounded to idempotent requeues;
  agent-plane lanes own cross-estate delegation.
- Multi-session safety: shared checkouts are BUSY until proven idle —
  `clone_idle_check.py` before any sweep; never reset-hard a dirty
  foreign checkout (estate-git-sweep-ops SKILL.md gate).

## PR-lane conventions observed 2026-12-12

- Lanes close-and-rebuild superseded PRs (`-rebuilt` heads) rather than
  iterate; check ALL PRs per head branch before judging a branch dead.
- Gemini CI auto-fix caps at 3 attempts — coverage-gate failures (99.0%
  line gate) need real test additions, not auto-fix.
- `git cherry` cannot prove supersession under squash-merge; use the
  touched-files diff check in estate-git-sweep-ops.

## Related

- `meta-brain-architecture-2026-12-11` — in-stack service deep-dive
- `meta-brain-built-2026-12-11` — the tick lane itself
- `delegation-model`, `notification-channels` — C2 store + channel policy
- `estate-pr-conveyor-2026-12-12` — sweep findings feeding this map
