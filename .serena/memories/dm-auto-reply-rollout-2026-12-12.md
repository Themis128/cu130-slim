# DM auto-reply rollout — 2026-12-12

State after Phase-1 enablement (all config lives in `social_accounts.meta_data`):

- facebook cloudless.gr page: `messenger_auto_reply` ENABLED (pre-existing, brand prompt, CF Workers AI, cooldown 300s, webhook-driven via `messenger_api`).
- linkedin baltzakis.themis + cloudless-gr page: `linkedin_auto_reply` ENABLED (pre-existing, 6h poll worker via browser sidecar).
- threads cloudless.gr: `threads_auto_reply` ENABLED tonight (copied FB cfg). `poll-threads-messenger` beat every 180s, verified live: `accounts_checked=1 errors=0`.
- instagram unified_login row `4f8be548-bb58-4f56-9a2a-2b8ee2060d6b`: `instagram_auto_reply` ENABLED tonight (same cfg). business_login row `42a4fdad` deliberately NOT enabled — the poll worker iterates every enabled IG row with independent seen-state; two rows on the same IG inbox would double-reply.
- IG BLOCKER / HUMAN GATE: both IG lanes return IGApiException/OAuthException code 200 "account owner has disabled access to Instagram Direct Messaging Outside of Instagram App". Owner must flip the phone IG app setting: Settings and privacy -> Messages -> Allow access to messages. Poll logs the error, retries every 3min, and should self-heal.
- Webhook DM lane note: `messenger_api` IG branch uses the `messenger_auto_reply` key (NOT `instagram_auto_reply`) — deliberately left unset to avoid double replies vs the poll worker.
- Verified live DB state 2026-12-12 01:40 EET: exactly five enabled DM configs exist — FB page `116436681562585`, IG `17841436821573754`, LinkedIn `108614163` + `a6JQwITmH3`, Threads `28663862479898217`. No `comment_auto_reply` account config exists.

## Phase 2 — post-comment auto-reply reconciliation

Three lanes appeared nearly simultaneously; do not merge them all:

1. PR #3623 (`comment_reply.py` webhook pass) — CLOSED unmerged. It was real-time but bypassed the stronger governance gates; its closure comment correctly warned that landing it beside a community lane would double-reply.
2. PR #3622 (`social_community` Meta scan + human-gated reply seeds) — CLOSED unmerged as superseded by the newer full-auto owner directive. Its spam-hide idea may be revived later only if it defers to the full-auto lane.
3. PR #3625 (`comment_autoreply` sweep) — the canonical path: full-auto LinkedIn + FB + IG inbound comment replies, analytics_events dedupe, quality/groundedness/style gates, escalation-only legal/refund/fraud handling, per-run/hour caps, and legacy human-gate queue ownership checks.

The closed webhook lane reportedly armed Meta comment subscriptions and per-account `comment_auto_reply` config, but live DB verification shows NO such config rows now. Treat any future webhook transport as dormant until rebuilt on top of the #3625 guardrails/dedupe contract. Never run webhook replies and the sweep lane independently against the same comment.

Not covered by the DM rollout: email replies (mail-triage lane) and any platform without an official comment read/reply path.
