---
name: cloudless-social-stack
description: Cloudless social automation stack conventions (CF carousel, LinkedIn org, n8n)
trigger: always_on
---

# Cloudless social stack

This repo runs Docker Compose (`cu130-slim`) with social-api, social-worker, n8n, Redis, Postgres.

## Product defaults

- LinkedIn carousels for **cloudless.gr** post as **Company Page** account `9c4451bb-e820-489f-8676-76ddbc788ffe`, not personal.
- **Email campaigns** (`/campaigns`, `/api/v1/email-campaigns`) must be unique (30-day dedup gate) and written in the Sofia Kakkava Visibility Era voice — subject=hook, one point, one CTA; `PLATFORM_GUIDES["email"]` + `voice_signature.email_formula` enforce it; UI has a "Draft with AI" button.
- **Funnel email sender** — customer-facing funnel mail (campaigns, drip clones, nurture, proposals, playbook, lead magnets) must go out From a `cloudless.gr` domain account, canonical owner mailbox `tbaltzakis@cloudless.gr` (the omv-ha submission account / `SMTP_USER`); agency lane exception: ALL agency_pipeline client mail (proposals, intake nudges, follow-ups, LOA, delight ladder) sends From `proposals@cloudless.gr` (`PROPOSAL_FROM_ADDR`) — a postfix virtual alias + CF catch-all into the same Maildir. Every `send_email()` with an external recipient also leaves a Sent-folder copy (`X-Cloudless-Sent-Archive` → dovecot Sieve → `Sent`); see omv-ha-mail skill. Never Gmail, Resend-default, or any non-`cloudless.gr` sender. `send_email(from_addr=)` is domain-locked to the `SMTP_FROM` domain; new campaigns default `meta_data.from_email` to the `SMTP_USER` mailbox.
- **Company email signature** — every customer-facing email (campaigns, proposals, follow-ups, nurture, playbook, survey, transactional, mautic) signs `— cloudless.gr team`; never a personal name. `app/services/company_brand.py::ensure_signature` enforces it at render entry in both shells (`email_brand.render_branded_html`, `funnel_email.render_funnel_html`); sender display name is `cloudless.gr team`. Reusable offer draft: campaign "OFFER TEMPLATE — Full Digital Department (clone me)".
- Carousel slide backgrounds use **ComfyUI FLUX.1-schnell GGUF** (local GPU, `media_gpu_lock`) → Cloudflare Workers AI FLUX schnell fallback; copy/NLP stays DMR (`ai/llama3.2`) + CF.
- Automate via **n8n** workflow `cloudless-cf-carousel-linkedin` when the user wants scheduling/webhooks.
- **Dev-apps → datalake → reports → per-channel publishing** — standing directive: pull live data from every connected social developer app (`devapps-sync`, 6h) → `analytics_events` → `export-datalake` (`lake/socialauto-devapps/*`, `socialauto-channel-actions/*`) → preprocessing + analytics (`datalake-insights`) → report sections → `devapp-channel-actions` → `schedule_report_actions` generates/schedules posts per channel. Never fabricate metrics; unhealthy accounts produce health/remediation actions, not posts.
- **Central brain orchestrates daily decisions** — `central-brain-daily` (06:30 Athens) collects devapp health, 7d engagement, follower snapshots and hot `trend_signals`, scores channels, journals the plan to `company_brain`, and dispatches post actions through `schedule_report_actions` (full-auto; unhealthy channels never post). Market adjustments come from `trend_signals` opportunity/early_window classifications.
- **Nextcloud always carries latest docs** — `sync-nextcloud-docs` (6h) mirrors merged documentation/architecture from GitHub master into Nextcloud Files at `SocialAuto/docs/repo/`. When docs or architecture change, they must reach Nextcloud on the next sweep — do not treat the mirror as optional.

## Social funnel (conversion → Polar on social.cloudless.gr)

- **LinkedIn CTA** — corporate value angle (server/cloud cost savings, real engineering outcomes). Point high-intent readers to the free 30-minute audit: `https://cloudless.gr/contact`. Post as the Company Page.
- **Consultation booking page** — `https://cloudless.gr/en/consultation` (canonical landing; `/consultation` 307s to it, locales en/el/fr/de). Live slot picker over `/api/calendar/*` (Cal.com → Google Calendar fallback, Athens time). Goes live with site PR #2364 merge+deploy; verify 200 before using it as a CTA target.
- **X CTA** — developer value angle (raw code improvements, p95 latencies, implementation wins — real numbers only). Point to the Polar-backed plans/starter kits: `https://social.cloudless.gr/pricing` (`BILLING_PROVIDER=polar`). `@TBaltzakis` profile website link already routes there (t.co shortcode — resolves to /pricing).
- Claims in posts must be real outcomes from this stack (e.g. 200s→10ms session polls) — never invented metrics.

## Agent skills (read and follow)

- `.devin/skills/cloudless-carousel-pipeline/SKILL.md`
- `.devin/skills/n8n-cloudless/SKILL.md`
- `.devin/skills/social-stack-ops/SKILL.md`

Per-channel content skills — `social-content-core` (shared rules, account map,
funnel, quality gate) plus `linkedin-content-ops`, `facebook-content-ops`,
`instagram-content-ops`, `threads-content-ops`, `x-content-ops`,
`tiktok-content-ops`, `messaging-channel-ops`. Read core before any channel.

Platform API ops skills — `meta-graph-ops`, `linkedin-graph-ops`,
`instagram-graph-ops`, `tiktok-api-ops`, `x-api-ops`, `whatsapp-ops`,
`viber-ops`, `bluesky-ops`, `slack-ops`, `monetization-ops`,
`polar-ops` — each wraps a
`backend/scripts/*_tool.py` CLI for token/credential/endpoint diagnostics.

## Safety

- Never print or commit `.env` secrets (`N8N_API_KEY`, admin passwords, Cloudflare tokens, `GITHUB_TOKEN`).
- Prefer skill scripts under `.devin/skills/*/scripts/` for deploy/trigger/status.
- Restart `social-worker` after publishing/worker code changes.

## Data-driven mandate

- **All skills are data-driven** — every decision (what/when/where to post,
  account/media/voice choice, platform health) must cite a live query:
  `posts`/`follower_snapshots`/`social_accounts`/`publish_queue`, the latest
  strategy brief, `company_brain.recall()` journals, Nextcloud Tables/Deck,
  Metabase MCP, or `scripts/*_tool.py` CLIs. Static heuristics are hints, not
  decisions. Canonical decision→surface map: `social-content-core` SKILL.md.

## Meta/Windows auth surface

- Windows 11 Meta PWAs (Facebook, Instagram, Threads, WhatsApp Desktop on the Edge "Personal" profile) unlock account switches and re-auth gates with a **Windows Hello passkey** (fingerprint/face). A passkey prompt during Meta account switching or login is a human gate — surface it to the owner; do not bypass or automate around it.
- NEVER rotate the Meta Account password — permanent owner directive (meta-account-ops).

## Meta credential recovery (phone-ADB lane)

- Canonical IG/Meta 2FA recovery runs on the Galaxy S22+ over ADB: `ig_backup_codes.py` (Accounts Center → 2FA → Backup codes) stores fresh codes as `META_BACKUP_CODES` (in the secret store / `.env` mirror — NEVER in plaintext memory files or docs: recovery codes, 2FA material and TOTP seeds are encrypted at rest everywhere, openssl aes-256-cbc pbkdf2, passphrase = `RESTIC_CONFIG_BACKUP_PASSWORD` in `.env` — user directive 2026-12-06, reference impl `home-ops/.serena/memories/meta-backup-codes-2026-12.md`); the goal state is capturing `INSTAGRAM_TOTP_SECRET` (a second authenticator — `eligible_for_multiple_totp` allows it), which wakes the ig-session autoheal probe.
- `META_TOTP_SECRET`/`_IG`/`_AC` and `META_BACKUP_CODES` are FB-side — Meta rejects them for Instagram. Valid IG backup codes exist ONLY in the phone app.
- The human gate is exactly ONE seed: the wireless-debugging toggle ON (unlocks the unattended ADB lane incl. Shizuku), one IG backup code pasted to chat, or the owner rotating the password themselves. Agents never rotate the Meta password.
- reCAPTCHA walls and fresh-browser logins are dead lanes — stop and escalate, don't hammer.
- Playbook: `meta-web-auth-ops`; phone driving: `ig-phone-config` / `ig-account-switch-ops`.

## Posting rule — every post goes through SocialAuto pipelines

- **Every post must pass through the SocialAuto pipelines** — never publish directly to a platform API, browser, or phone app outside the stack. This applies to all channels (LinkedIn, Instagram, Threads, Facebook, X, TikTok, Bluesky, Telegram, WhatsApp, email) and to both generated and hand-written copy.
- Going through the platform means: `posts`/`publish_queue` rows created via `/api/v1/content/*` (or a skill's documented pipeline), media via the media library (`media_assets`), captions through the publish-path quality gate (spellcheck + gibberish + publish gate). Direct platform calls bypass dedup, quality gates, audit trail, and metrics — they are not allowed.
- Exception: phone-ADB engagement *acts* (likes/comments/follows — actions the APIs can't perform) are governed by the `*-engagement` skills and are not posts. Posting content itself is never an exception.
- If a post genuinely can't go through the pipeline (platform has no API path and no sidecar), stop and flag it to the user instead of improvising a direct publish.

## LinkedIn newsletter editorial policy

- Every LinkedIn newsletter issue must be audited with `.devin/skills/linkedin-newsletter-optimizer/scripts/newsletter_optimizer.py` before enqueueing. Do not treat prompt review as sufficient.
- Visible newsletter body and post commentary must not use em dashes, en dashes, figure dashes, horizontal bars, minus signs, or dash bullets. Minimize hyphenated compounds where natural language allows it. Canonical technical identifiers may remain linked even when the visible text is simplified.
- Security, AI, quantum, statistics, and expert claims must carry numbered citations and a source list. Prefer primary sources such as CISA, NIST, OpenJDK, Oracle, Python, PHP, GAO, vendor research, and peer reviewed work.
- Newsletter infographics must use Cloudless brand elements: dark navy `#0b1220`, teal `#22d3e6`, Work Sans when available, the Cloudless wordmark text, `cloudless.gr`, and the approved tagline where it fits.
- Newsletter CTAs must use `cloudless.gr` only and carry UTM parameters that match the campaign slug.
- AI era, quantum readiness, and legacy language risk must be framed with evidence and practical defensive advice. No fear-only content and no unsupported exploitation claims.
- Publication must use the SocialAuto newsletter queue (`POST /api/v1/newsletter/issues`) and the documented LinkedIn newsletter pipeline. Verify the issue state before retrying because timeouts do not prove failure.
