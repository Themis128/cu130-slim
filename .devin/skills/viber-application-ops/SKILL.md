---
name: viber-application-ops
description: >
  Viber chatbot application pipeline — the ONLY creation path since 2024-02-05
  is a commercial application to Rakuten Viber (verified web research
  2026-12-10: help.viber.com articles 15247629658525 + 15383950711197).
  Automates everything except the one owner decision: prepares the
  application package, drives the inquiry submission, watches the mailbox
  for Rakuten's reply, and surfaces the commercial terms for the owner's
  yes/no. Use when the viber gate comes up or Rakuten replies. Tool:
  scripts/viber_apply.py.
---

# Viber application ops — automate everything except the money decision

## Verified facts (web research 2026-12-10)

- Since 2024-02-05 new chatbots require a commercial application — either
  through a verified official partner or directly to the Rakuten Viber team.
  There is no self-serve bot creation anywhere (partners.viber.com retired).
- Commercial model once approved: license fee + chatbot-INITIATED messages
  are paid; welcome messages and 24h-session messages are free/unlimited.
- Conclusion: Viber is inherently a paid channel at the contract level —
  the license-fee yes/no is the owner's one decision. Everything before and
  after that decision is automatable.

## The pipeline

1. `viber_apply.py prepare` — writes the application package (business
   identity cloudless.gr, use case, volume estimate, contacts) to
   `/tmp/viber_application.md` — review/edit before submitting.
2. `viber_apply.py submit` — drives the inquiry to Rakuten Viber's team.
   VERIFIED WORKING LANE (2026-12-10): `forbusiness.viber.com/en` → "Talk to
   us" anchor `#form_f2068195-…` opens a HubSpot multi-step modal —
   do NOT use help.viber.com Zendesk (anonymous /requests/new redirects to
   the help home = sign-in wall). Drive on the adhoc bridge
   (`browser-novnc-adhoc:9224`, `/session/evaluate`): pick business size
   (hsfc combobox — click input then `li[role=option]`, NOT free text),
   goal radio ("I want to communicate with my customers" for chatbot),
   then the details step (firstname/lastname/email/jobtitle/company +
   targeting-country checkboxes; office location is a preset dropdown),
   Submit → "Form is submitting" → verify modal closes. reCAPTCHA is
   invisible and can wedge the submit — re-check after ~45s. NOTE: the
   form has NO free-text message field — the package details ride in a
   follow-up reply when Rakuten answers (watch lane). Bridge is shared:
   pre-flight with retries on 409, and never assume the submit landed —
   confirm via mailbox watch. Never fabricates business facts; the
   package is the source.
3. `viber_apply.py watch` — mailbox poll for replies from viber.com /
   rakuten domains; on hit, extracts the commercial terms and alerts
   Telegram #ops with the exact decision the owner must make.
4. The day a bot exists: `viber_phone_capture.py` (viber-bot-ops) pulls
   the token off the phone unattended — already built.

## Cost-rule note

Applying is free. Do NOT sign/pay anything programmatically — the alert
stops the pipeline for the owner's decision per the cost rule.
