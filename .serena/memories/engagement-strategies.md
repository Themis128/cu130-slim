# Social media engagement strategies (owner directive 2026-12-09)

Serena orchestrates engagement as a first-class lane, distinct from publishing:

## Per-platform engagement lanes (dedicated skills)
- linkedin-org-engage: Company Page engagement via CM API (reactions/comments,
  Standard tier on app 264925843) + linkedin-connect-ops (connection invites,
  Voyager relationships endpoint, 5/day pacing for cohort drains)
- facebook-engagement / instagram-engagement / threads-engagement / tiktok-engagement:
  per-platform act lanes — likes/comments/follows that APIs can't do go through
  phone-ADB (the sanctioned exception to the pipeline rule — engagement ACTS are
  not posts)
- engagement-browser-ops + engagement-ops: shared browser-driven engagement infra

## The 3C comment doctrine
Comments = Compliment + Contribution + Conversation — outbound comments carry
value, never spam. High-risk comments pause at the Human Gate review queue.

## Pacing + guardrails (bot-guardrails)
- Human-like pacing, rate limits, anti-spam patterns — never burst
- Platform throttles are design inputs, not obstacles to defeat: LinkedIn 5-invite/day,
  respect 429s fully, never probe a live circuit (every probe extends the block)
- recruiting bot mode exists for personal Messenger auto-reply with CV link

## Engagement measurement + steering
- Engagement feeds analytics_events → datalake-insights → central-brain scoring:
  the brain steers engagement effort toward channels with real return
- platform-fit-ops is the single source of truth for per-platform audience mindset —
  engagement style matches what each network rewards
- Unhealthy accounts produce remediation, not engagement theatre — never fake activity

## Cross-channel integration (cross-channel-ops)
ONE utm_campaign slug per campaign across social+email+ads — engagement is part
of the holistic strategy, not a standalone channel.
