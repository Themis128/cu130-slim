# SocialAuto user guides

Step-by-step guides for everyday SocialAuto workflows.

## Quick start

1. [Getting started](01-getting-started.md) — first login, team setup, and health checks.
2. [Connecting social accounts](02-connecting-accounts.md) — link LinkedIn, X, TikTok, Facebook, Instagram, and Threads.
3. [Media library](03-media-library.md) — upload, generate, tag, and organise media.
4. [Creating a post](04-creating-a-post.md) — composer, previews, scheduling, and publishing.
5. [LinkedIn carousel](05-linkedin-carousel.md) — generate and publish a Cloudflare-only PDF carousel.
6. [Analytics and queue](06-analytics-and-queue.md) — review performance and manage scheduled content.
7. [Cloudflare database failover](07-cf-database-failover.md) — D1/KV/Vectorize primary with local Postgres/Redis/Chroma failover, sync, and replay.
8. [Brand identity setup](08-brand-identity-setup.md) — create brand DNA, voice, visual identity, and shareable guidelines.
9. [AI media enhancement](09-ai-media-enhancement.md) — background removal, upscaling, smart crop, quality scoring, platform presets, and batch processing.
10. [TikTok content posting](10-tiktok-content-posting.md) — upload drafts, direct publishing, media transfer, privacy, and status tracking.
11. [Meta lead capture](11-meta-lead-capture.md) — WhatsApp Flows + Messenger + Instagram DM lead capture into SocialAuto Leads.
12. [Telegram bot](12-telegram-bot.md) — BotFather token, HTTPS webhook, send messages, and AI auto-reply.
13. [Analytics digests](13-analytics-digests.md) — daily/weekly/monthly Slack + email reports: growth, MoM, forecast, funnel, and manual triggers.
14. [Daily strategy brief](14-daily-strategy-brief.md) — the 10:30 Athens morning brief: platform pulse, content pillars, playbook, messaging-channel note, and manual triggers.
15. [Weekly blog article](15-weekly-blog-article.md) — DMR-generated article published to cloudless.gr/blog via the R2 datalake, plus the LinkedIn post that links to it (Mondays 09:00 Athens).
16. [Cross-promo drip](16-cross-promo-drip.md) — grow a target profile by dripping platform-native "follow me" posts from other accounts, quality-gated at SEO ≥90.
17. [X free web fallback](17-x-web-fallback.md) — cookie-auth tweety/twscrape fallback when the X API is out of credits: cookie export, safety limits, circuit breaker, ToS risk.
18. [Monthly checklist update](18-monthly-checklist.md) — refresh the 12-Automation Checklist PDF on cloudless.gr/links and announce it across all social channels (1st of each month).
19. [Nextcloud client portals + Talk](19-nextcloud-client-portals.md) — per-client portal folders on cloud.cloudless.gr, share-link rules, public Talk consult room, CGNAT limits, retention.
20. [Meta organic growth](20-meta-organic-growth.md) — free, media-backed cross-publishing to connected Facebook, Instagram, and Threads accounts.
21. [Sales-funnel audit](21-funnel-audit.md) — live stage counts, weakest-transition detection, and the auction warning (fix conversion before buying traffic).
22. [Lead-gen readiness audit](22-leadgen-audit.md) — capture surfaces, DM lead lanes, UTM discipline, and 30d lead volume checked live.
23. [Synigoros complaint status](23-synigoros-complaint-status.md) — poll the Ombudsman tracking page via the adhoc bridge; failure states and change alerts.

- [Funnel email layout](24-funnel-email-layout.md) — shared branded HTML layout for every funnel/lifecycle email (text + HTML, CTA button)
- [Offer countdown token](25-offer-countdown.md) — live days/hours/minutes `{countdown}` in posts, cross-posts and campaign emails
- [Nextcloud Talk messenger bridge](26-nextcloud-talk-messenger-bridge.md) — read + answer FB/IG/LinkedIn DMs as Talk rooms (Android + desktop clients)
- [Inbox intent triage](27-inbox-intent-triage.md) — unread DMs classified per sweep; business/question threads escalate as one Telegram intel alert

## Product plans

- [AI Branding expansion plan](../plans/ai-branding-expansion-plan.md) — full roadmap for brand identity, voice, visual, compliance, monitoring, and autonomous content.

## Who these guides are for

- **Editors** creating and scheduling content.
- **Admins** connecting accounts and managing media.
- **Owners** monitoring analytics and team usage.

## Conventions

- UI labels use **bold** (`**Connect account**`).
- API examples use `POST /api/v1/...`.
- Optional steps are marked *optional*.
