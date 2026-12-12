---
name: comment-autoreply-ops
description: Operate the inbound comment-reply automation — the full-auto `comment_autoreply_sweep` lane (LinkedIn/FB/IG, PR #3625), the gated `social_community` moderation lane (PR #3622), DM auto-reply configs, dedup/ownership contract between them, env flags, kill switch, and troubleshooting. Use when asking "are comment replies working", "why did/didn't the bot reply", tuning caps or platforms, or extending comment replies to new channels.
---

# Comment auto-reply ops

Owner directive (2026-12-12): when a person asks something on our posts /
newsletter / media, the stack answers **full-auto** — with guardrails, never
unguarded.

## Lane map — who owns what

| Lane | Cadence | Behavior | Status |
|---|---|---|---|
| `comment_autoreply_sweep` (worker task, `app/worker/tasks/comment_autoreply.py`) | every `COMMENT_AUTOREPLY_INTERVAL_MIN` (30m) | fetch comments → classify → DMR draft → quality+groundedness+style gates → post via official API | **PR #3625** — auto-merge armed; env staged in `deploy/socialauto-standalone/.env` |
| `social_community` moderation (`app/services/social_community.py` + `moderate_social_community` beat) | 2h RotatingPhaseSchedule | classify → spam hide (`IG_COMMENT_HIDE`/`FB_COMMENT_HIDE`, default alert-only) → seed `pending_human_gate` reply actions | **PR #3622** — auto-merge armed, hot-patched live |
| Webhook instant-reply (`app/services/comment_reply.py` + messenger webhook) | real-time | immediate public reply, no review | **CLOSED — PR #3623**, superseded; do not resurrect without dedup design |
| DM auto-reply (`messenger_auto_reply` / `linkedin_auto_reply` / `threads_auto_reply` / `instagram_auto_reply` in `meta_data`) | per-platform poll/webhook | AI DM replies, already live | FB page + LinkedIn + Threads ON; IG config ON but platform-blocked (see below) |

## Ownership / dedup contract (do not regress)

Exactly **one** public reply per comment, ever:

1. `analytics_events` row with `event_type='comment_autoreply'` and
   `platform_event_id='comment:{platform}:{id}'` — written on FIRST sighting;
   the row existing at all is the dedupe marker. `meta_data.outcome` records
   what happened (`replied`, `skipped-*`, `draft-failed`, `alerted`,
   `owned-by-gate-queue`, `hourly-capped` is NOT recorded so it retries).
2. `engagement_actions` `pending_human_gate` rows carrying
   `meta_data.reply_to_comment` — seeded by gated lanes (LinkedIn community,
   Meta community #3622). `comment_autoreply` skips any comment found there
   (`_seeded_in_human_gate`, extended to all platforms in `e10e14733`).
3. Residual race: if the autoreply lane replies FIRST, #3622 can still seed a
   gated action for the same comment — flagged on #3622; the durable fix is
   #3622 gating its FB/IG reply-seeding behind an env flag (moderation stays).

## Env surface (`deploy/socialauto-standalone/.env` — prod compose only)

| Var | Default | Meaning |
|---|---|---|
| `COMMENT_AUTOREPLY_ENABLED` | `false` | master kill switch; task no-ops when unset/false |
| `COMMENT_AUTOREPLY_PLATFORMS` | `linkedin,facebook,instagram` | comma list |
| `COMMENT_AUTOREPLY_INTERVAL_MIN` | `30` | sweep cadence (seconds ×60 in beat) |
| `COMMENT_AUTOREPLY_MAX_PER_RUN` | `8` | replies per sweep |
| `COMMENT_AUTOREPLY_MAX_PER_HOUR` | `10` | hourly cap across sweeps |
| `COMMENT_AUTOREPLY_MAX_POST_AGE_D` | `14` | only comments on posts newer than this |
| `COMMENT_AUTOREPLY_SCAN_POSTS` | `10` | recent posts/media scanned per account |

Deliberately NOT in root `.env` — duplicate bind-mount workers would
double-fire. After editing the standalone `.env`, recreate the default
queue worker (`social-worker-default` in the `socialauto-standalone` project).

## Safety contract (what the code enforces)

- spam/abuse → recorded + silently ignored, never answered, never alerted.
- legal/refund/fraud/scam → P2 Telegram escalation, **no** public reply.
- pricing → funnel CTA answer (cloudless.gr/contact free audit), never invented numbers.
- every draft passes `quality_gate` + `groundedness_check` + `comment_style_check`
  — any failure means silence.
- self-loop guards: own IG username / FB page id / LinkedIn org actors skipped.
- FB replies nest under top-level comments only (`parent` skipped).
- caps + jittered 20–75s pacing between posts.

## Platform scope requirements

- **LinkedIn**: org comments via CM API (app 264925843, Standard tier).
- **Facebook Page**: `pages_manage_engagement` (+ `pages_read_engagement`) —
  check Meta App Review covers them; a 403 on reply = missing scope.
- **Instagram**: `instagram_manage_comments` (business_login) /
  `instagram_business_manage_comments` (fb_onboarding) — verify the in-flight
  App Review includes it; 403 = scope gap.
- **Threads / X / TikTok**: no comment-reply lane (no webhook/CM surface).
  TikTok falls back to phone-ADB engagement acts.

## Ops

### Status dashboard

```bash
python3 .devin/skills/comment-autoreply-ops/scripts/comment_autoreply_status.py
python3 .devin/skills/comment-autoreply-ops/scripts/comment_autoreply_status.py --json
```

Read-only. Shows env flags, 7d outcome counts per platform, latest events,
pending gated-queue seeds, hourly cap headroom. Needs `social-postgres`
container reachable (`docker exec`).

### Disable / re-enable

```bash
# in deploy/socialauto-standalone/.env
COMMENT_AUTOREPLY_ENABLED=false   # then recreate social-worker-default
```

The task no-ops cleanly; already-recorded `analytics_events` rows remain the
dedupe marker, so re-enabling does not replay old comments.

### Verify a reply actually posted

1. `comment_autoreply_status.py` → look for `outcome=replied` rows.
2. `docker logs social-worker-default --since 1h | grep autoreply`.
3. Check the platform surface directly (Graph `/{comment-id}/comments` or the
   post UI) — `replied` outcome means the API accepted, not that it rendered.

### Common failures

| Symptom | Likely cause |
|---|---|
| `scanned` stays 0 | accounts not `status='active'`, or `COMMENT_AUTOREPLY_ENABLED` false, or wrong `COMMENT_AUTOREPLY_PLATFORMS` |
| `draft-failed` outcomes | DMR/CF AI unreachable or quality gates rejecting — check worker logs for the `reason` |
| `fetch failed` errors | token expired / missing scope — run `meta-graph-ops` / `instagram-graph-ops` token probes |
| `hourly-capped` | working as designed; replies resume next hour |
| double replies | gated-lane race — see ownership contract; check `engagement_actions` for a seeded action on the same comment id |

## IG DM human gate (related, still open)

IG DM auto-reply config is enabled but the IG API refuses DM access:
*"account owner has disabled access to Instagram Direct Messaging Outside of
Instagram App"*. Owner must flip **IG app → Settings and privacy → Messages →
Allow access to messages** on the phone; the 3-min poll self-heals after.

## Files

- `social-automation/backend/app/services/comment_autoreply.py` — classify,
  draft, platform fetchers/repliers, dedupe, caps.
- `social-automation/backend/app/worker/tasks/comment_autoreply.py` — sweep task.
- `social-automation/backend/tests/unit/test_comment_autoreply.py` — 30+ tests.
- `social-automation/backend/app/services/social_community.py` — #3622 moderation lane.
- `scripts/workforce_audit.py` — `comment-autoreply` roster entry (48h escalation).
- Memory: `.serena/memories/comment-autoreply-2026-12-12.md` (author lane),
  `.serena/memories/dm-auto-reply-rollout-2026-12.md` (DM rollout).
