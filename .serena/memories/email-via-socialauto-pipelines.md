# Email funnel via SocialAuto pipelines (owner directive 2026-12-09)

ALL funnel email — campaigns, drip clones, nurture ladders, proposals,
playbook sequences, survey sends, lead-magnet autoresponders — must flow
through the SocialAuto pipelines: /api/v1/email-campaigns + send_email()
service lanes, never ad-hoc SMTP sends or external tools (no direct mautic
blasts bypassing the platform, no manual Gmail sends).

Why: the pipeline carries the non-negotiables — 30-day dedup gate, Sofia
Kakkava voice enforcement, cloudless.gr domain-locked sender (tbaltzakis@
canonical / proposals@ agency lane), company signature ("— cloudless.gr
team"), Sent-folder archiving, suppression list, per-recipient
unsubscribe/survey tokens, EspoCRM attribution write-back, datalake export.
Bypassing the pipeline skips every one of those.
