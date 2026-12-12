# Meta comment-reply automation (IG + FB Page) — 2026-12-12

PR #3622 `feat/meta-community-replies` — extends the LinkedIn community lane
(`linkedin_community` service + `moderate_linkedin_community` beat) to Meta.

## What runs now (all three lanes live)

- **LinkedIn** (pre-existing): `linkedin-community-moderation` every 2h →
  comments on org posts → dedup → classify → lead/question seed gated
  reply drafts → `linkedin_feed.comment(parent_comment=…)` as the org page.
- **Instagram + Facebook** (new): `social-community-moderation` every 2h
  (RotatingPhaseSchedule(2, 37, salt=social-community-moderation)) →
  `social_community.ig_post_comments` + `fb_post_comments` → dedup via
  `analytics_events` (`ig_community_comment` / `fb_community_comment`) →
  `classify_comment` → spam → hide gated by `IG_COMMENT_HIDE`/`FB_COMMENT_HIDE`
  (default 0 = alert-only) → lead/question → `_seed_reply`.

## Reply path

Seeded `EngagementAction(platform, action='comment', score=9.5,
status='pending_human_gate')` with `meta_data`:
- `reply_to_comment` — platform comment id (IG comment id / FB comment id /
  LinkedIn comment URN)
- `commenter_text` — grounding source for `_preflight_comment`
- `social_account_id` — pins WHICH account replies (actor resolves this row)
- `source` = `community_reply`

Dispatch beat drafts a reply (commenter_text-aware prompt — now
platform-aware, was hardcoded "LinkedIn page"), `serena_review` promotes
score>=7 drafts to `pending`, preflight grounds + style-checks, then the
actor posts: `ig_actor` → `instagram_api.reply_to_comment` (resolves the
owning account via social_account_id, both token lanes supported);
`fb_actor` → `facebook_api.reply_comment`; linkedin → org comment.

## Guards

- Dedup: `analytics_events.platform_event_id` = comment id, and
  `meta_data->>'reply_to_comment'` lookup in `_seed_reply`.
- Own-author exclusion: IG `username == account.username`, FB `from.id ==
  page_id`, LinkedIn org-URN actor skip, plus `filter=toplevel`.
- COMMENT_REQUIRE_APPROVAL default on → drafts always pass serena_review
  (ENGAGE_SERENA_REVIEW=1) or human approve; Slack+TG gate pings fire per draft.
- workforce_audit worker `social-community-moderation` registered
  (autonomy=review).

## Deploy state

Hot-patched into socialauto-standalone containers via `docker cp`
(image-only mounts — the sanctioned fallback): social-worker-default,
celery-beat, social-api; restarted worker+beat. Durable on image rebuild
after #3622 merges. Scan verified live: 2 IG accts (cloudless.gr fb-lane,
t_baltzakis biz-lane) + 1 FB page, 16 media + 8 posts, 0 comments in 168h.

## Not covered

- TikTok comments — no `comment.list` grant; would need sidecar scrape or
  phone-ADB. Threads API replies endpoint not wired. X write-only.
- Newsletter article comments ride the org-post scan (shares); dedicated
  article-URN scan unbuilt.
