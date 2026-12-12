# comment-autoreply — full-auto inbound comment replies (2026-12-12, PR #3625)

Owner directive: when a person asks something on our posts / newsletter / media,
the stack answers FULL-AUTO. Implemented as a new worker lane.

## What it is

- `app/services/comment_autoreply.py` — guardrails + DMR drafting + platform adapters.
- `app/worker/tasks/comment_autoreply.py` — `comment_autoreply_sweep` beat (30 min).
- Platforms wave 1: LinkedIn org (CM API), Facebook Page (Graph), Instagram business (Graph).
- Activated in PROD: `COMMENT_AUTOREPLY_ENABLED=true` staged in
  `deploy/socialauto-standalone/.env` ONLY (deliberately not the root .env — the root
  duplicate workers on bind mounts would otherwise double-fire; standalone is prod).
- Kill switch: set the env false + worker restart. Task no-ops cleanly when disabled.

## The safety contract (full-auto ≠ unguarded)

1. spam/abuse → silently ignored, never answered, never alerted.
2. legal/refund/fraud/scam → P2 Telegram escalation, NO public reply — owner judgment.
3. pricing questions → funnel CTA answer (cloudless.gr/contact free audit) — never invented numbers.
4. every draft passes quality_gate + groundedness_check + comment_style_check or NOTHING posts.
5. one reply per comment ever — analytics_events dedupe (`comment_autoreply` /
   `comment:{platform}:{id}`); the row existing at all is the dedupe marker.
6. caps: COMMENT_AUTOREPLY_MAX_PER_RUN=8, MAX_PER_HOUR=10, jittered 20-75s pacing between posts.
7. self-loop guards: own IG username / FB page-id / LinkedIn org actors never ingested.
8. legacy human-gate ownership: comments parked in the approval queue BEFORE this lane
   (meta_data.reply_to_comment) are skipped here — nobody ever gets two public replies.

## Coordination facts (do not regress)

- `linkedin_community._seed_reply` now DEFERS to this lane when COMMENT_AUTOREPLY_ENABLED —
  the moderation lane keeps spam-hide but no longer seeds human-gated replies.
- FB methods added: `list_page_posts` / `list_post_comments` / `reply_to_comment`
  (pages_read_engagement + pages_manage_engagement scopes needed — check Meta app
  review covers them; if reply posts 403 the scope is the reason).
- IG `list_recent_media` now carries comments_count (additive, backward-compatible).
- IG replies need `instagram_manage_comments` — verify the in-flight App Review includes it.
- Workforce roster entry `comment-autoreply` in scripts/workforce_audit.py with
  evidence contract (max created_at of comment_autoreply events) + 48h escalation scan.

## Gotchas hit during build

- The `\b` backspace-mangling struck AGAIN: writing regex `\b` through nested
  shell heredocs produces a literal 0x08 byte in the file. Fix lane: write the
  patcher script with the write tool, never inline `\\b` through wsl.exe quoting.
- "integrate" false-matched pricing regex `rate` — word boundaries matter.
- analytics_events requires occurred-at semantics — check the model; it uses
  `occurred_at` NOT NULL plus `created_at` default.
- linkedin `org_post_comments` carries NO post text — the task builds a
  post_urn→text map from `linkedin_feed.list_posts` for grounding.

## Verification status

- 42/42 unit tests pass (classification/prompt/dedupe contract); ruff clean.
- CI + live sweep verification pending at write time — after merge+deploy,
  first sweep evidence: worker log `autoreply <platform> replied to ...` lines
  and `SELECT count(*) FROM analytics_events WHERE event_type='comment_autoreply'`.

## 2026-12-12 late amendment — Meta moderation rebuild + identity guard

- The parallel `social_community` PRs (#3622/#3640/#3642) were CLOSED unmerged during the stale-snapshot sweep; earlier notes claiming that lane had shipped were false. The durable rebuild lands scan/classify/spam-hide + ops alerts, but public replies remain owned by `comment_autoreply`.
- `SOCIAL_COMMUNITY_SEED_REPLIES` defaults off. If ever enabled, reverse dedupe checks `comment_autoreply` analytics rows before seeding a human-gated reply, closing the double-reply race documented in BACKLOG.
- IG comment automation is hard-allowlisted to business `cloudless.gr`; personal `t_baltzakis` is excluded even if `COMMENT_AUTOREPLY_IG_USERNAMES` accidentally names it. Business-login rows use graph.instagram.com via `use_business_login_api`.

## 2026-12-12 documentation + coverage closeout

- Canonical docs are synchronized with the ownership contract: `docs/comment-reply-automation-architecture.md`, `docs/application-architecture.md`, `docs/CODEMAP.md`, and `docs/ops/loop-contract.md` now state that Meta moderation is scan/classify/spam-hide + ops alerts by default, while public replies belong to `comment_autoreply`; `SOCIAL_COMMUNITY_SEED_REPLIES=1` is legacy opt-in only.
- Coverage repair for PR #3672: `test_social_community.py` now covers both new social-community modules at 100% line coverage in the targeted run; the new Graph reply paths in `ig_actor`/`fb_actor` and the added Facebook Graph methods are unit-covered. Targeted run: 153 passed; ruff clean.
