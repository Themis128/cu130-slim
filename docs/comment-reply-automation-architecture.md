# Comment-reply automation architecture

Status: live design — full-auto sweep landed via PR #3625; Meta moderation rebuild lands via PR #3672.
Owner directive (2026-12-12): when a person asks something on our posts / newsletter / media, the stack answers **full-auto** — with guardrails, never unguarded.
Ops skill: `.devin/skills/comment-autoreply-ops/SKILL.md`. Evidence CLI: `backend/scripts/autoreply_tool.py`.

## Lane map — who owns what

| Lane | Trigger | Behavior | Code |
|---|---|---|---|
| `comment_autoreply_sweep` | beat every `COMMENT_AUTOREPLY_INTERVAL_MIN` (default 30m) | fetch comments on recent own posts → classify → DMR draft → quality+groundedness+style triple gate → post reply via official API, jittered human pacing | `app/services/comment_autoreply.py`, `app/worker/tasks/comment_autoreply.py` |
| `social_community` moderation (Meta) | 2h RotatingPhaseSchedule | classify inbound FB/IG comments → spam hide (`IG_COMMENT_HIDE`/`FB_COMMENT_HIDE`, default alert-only) → lead/question ops alerts; public replies defer to `comment_autoreply` by default, with legacy human-gate seeding opt-in via `SOCIAL_COMMUNITY_SEED_REPLIES=1` | `app/services/social_community.py`, `app/worker/tasks/social_community.py` |
| `linkedin_community` moderation | beat | same shape for LinkedIn org comments; `_seed_reply` defers to the autoreply lane | `app/worker/tasks/linkedin_community.py` |
| DM auto-reply | per-platform poll/webhook | AI replies inside Messenger/LinkedIn/Threads/IG direct messages — a different surface (private, not public comments) | `tasks/*_messenger.py` |
| Webhook instant-reply | — | **CLOSED (PR #3623), superseded** — do not resurrect without dedup design | `app/services/comment_reply.py` |

## Ownership / dedup contract — do not regress

Exactly **one** public reply per comment, ever. Two cooperating markers:

1. `analytics_events` row with `event_type='comment_autoreply'` and
   `platform_event_id='comment:{platform}:{comment_id}'` — written on FIRST
   sighting of the comment. The row existing at all is the dedupe marker.
   `meta_data.outcome` records what happened: `replied`, `skipped-*`,
   `draft-failed`, `alerted`, `owned-by-gate-queue`. (`hourly-capped` is NOT
   recorded, so capped comments retry on the next sweep.)
2. `engagement_actions` rows in `pending_human_gate` state carrying
   `meta_data.reply_to_comment` — seeded only when a moderation lane's opt-in
   seeding flag is enabled. `comment_autoreply` skips any comment found there
   (`owned-by-gate-queue` outcome).

The full-auto lane never double-posts; the gated lanes never race it. Whichever
lane sights the comment first owns it.

## Guardrail contract — never regress

| Bucket | Examples | Behavior |
|---|---|---|
| spam | crypto, f4f, "dm me", promo links | silently ignored — no reply, no alert |
| abuse | insults, hate speech | silently ignored |
| escalate | legal, refund, fraud, chargeback, scam claims | **P2 Telegram to owner, NO public reply** — owner judgment only |
| pricing | "how much", cost, τιμή | reply with the free-audit CTA (`cloudless.gr/contact`) — never invented numbers |
| question / praise / lead / other | everything else | DMR-drafted grounded reply, posted full-auto |

Additional invariants:

- Every draft must pass `normalize_llm_comment` + `groundedness_check` +
  `comment_style_check` (the same triple gate outbound engagement uses). A
  failed gate means silence, never a bad public reply.
- Replies are grounded in the actual post text — the drafter receives the post
  body so answers reference what was actually said.
- Human pacing: max 8 replies per sweep, 10/hour rolling cap, jittered 20–75s
  gaps between posts.
- Self-loop guards: comments authored by our own page/persona accounts are
  never answered.
- Posting rule compliance: replies go through the official platform APIs with
  stack-managed tokens inside the pipeline (audit trailed in
  `analytics_events`), never through browser/phone improvisation.

## Platform coverage

| Platform | Read | Reply | Notes |
|---|---|---|---|
| LinkedIn Company Page (+ newsletter comments — same surface) | Community Management API (`org_post_comments`) | `linkedin_feed.comment` | Standard tier already granted |
| Facebook Page | `list_comments` (Graph) | `reply_to_comment` | needs `pages_manage_engagement` — watch for 403s |
| Instagram @cloudless.gr | media comments (Graph) | `reply_to_comment` | needs `instagram_manage_comments` — in-flight App Review scope |
| LinkedIn personal / X / TikTok | not yet | not yet | X read is paid-tier gated; TikTok scope-gated |

If replies start 403ing per platform, the cause is token scope, not code — the
lane logs and records the failure rather than crashing. Triage runbook lives in
the ops skill.

## Configuration / kill switch

- `COMMENT_AUTOREPLY_ENABLED` (default false) — master switch, staged in
  `deploy/socialauto-standalone/.env`.
- `COMMENT_AUTOREPLY_INTERVAL_MIN` (30), `COMMENT_AUTOREPLY_MAX_PER_RUN` (8),
  `COMMENT_AUTOREPLY_HOURLY_CAP` (10).
- `COMMENT_AUTOREPLY_PLATFORMS` — comma list, default `linkedin,facebook,instagram`.
- `SOCIAL_COMMUNITY_SEED_REPLIES` (default false) — opt-in legacy
  `pending_human_gate` reply seeding in the Meta moderation lane. Leave off in
  normal operation so `comment_autoreply` is the single public-reply owner.
- `IG_COMMENT_HIDE` / `FB_COMMENT_HIDE` (default false) — spam-hide actuation;
  when off, spam is journaled and alerted for human judgment instead.

## Data flow

```
platform APIs (poll 30m)
  → comments on recent own posts (post_targets / social_accounts)
  → dedupe check (analytics_events + engagement_actions gate queue)
  → heuristic classify (spam/abuse/escalate/pricing/question/praise/lead)
  → DMR draft grounded in post text (local LLM, zero cost)
  → triple gate (quality + groundedness + style)
  → official API reply post (jittered pacing)
  → analytics_events outcome row (the audit + metrics trail)
  → escalate bucket: send_telegram_alert P2 instead of a public reply
```

## Evidence / verification

- `docker exec social-api python3 /app/scripts/autoreply_tool.py status` —
  per-platform outcome counts.
- Worker logs: `autoreply <platform> replied to ...` lines.
- `scripts/workforce_audit.py` supervises the beat like every other worker.
- Telegram ping on first live fire (one-shot ops watcher, not part of the
  product lane).
