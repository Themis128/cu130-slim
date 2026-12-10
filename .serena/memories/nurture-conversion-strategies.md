# Funnel nurturing + conversion strategies (owner directive 2026-12-09)

Serena runs nurture and conversion as measurable stage-machine lanes:

## Stage machine (funnel-ops audit)
audience → engaged → lead → nurtured → opportunity → won — live stage counts
from Postgres + EspoCRM, stage-to-stage conversion rates, weakest-link detection.
The auction warning: traffic growth without conversion erodes margin — never
scale the top while a lower stage is broken.

## Nurture ladders (pipeline-assets-ops)
- Quiet-lead sequence: 24h nudge → 3d pain angle → 7d clean break, wired into
  the daily nurture sweep (quiet_lead_followup.py)
- Implementation Kit autoresponder = the nurture ladder backbone
- Email campaigns: unique (30d dedup), Sofia Kakkava Visibility Era voice —
  subject=hook, one point, one CTA; signed "— cloudless.gr team"
- survey-funnel + email-survey-funnel: survey tokens per recipient, suppression
  list enforced, IntraVox feeds, EspoCRM attribution

## Conversion surfaces + sales kit
- Free 30-min audit → audit_worksheet.py prep → letter_of_agreement.py €800/14-day LOA
- Consultation booking: cloudless.gr/en/consultation live slot picker
- Polar-backed plans/starter kits at social.cloudless.gr/pricing (developer lane)
- 14-day onboarding checklist post-won (client-lifecycle-ops): payment-link proposals,
  won→kickoff+intake, testimonial→proof, 30/60/90-day delight ladder, support→Case triage

## Conversion measurement
- funnel-reports-ops: morning executive digest (publishing truth + funnel pulse +
  exceptions), UTM→booking attribution, weekly content scoreboard, monthly funnel
  economics — attribution data drives nurture decisions, never vibes
- Proposals lane: proposals@cloudless.gr for all agency_pipeline client mail
