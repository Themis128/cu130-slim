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
2. `viber_apply.py submit` — emails the inquiry to the Rakuten Viber
   team at **cecile.tizon@viber.com** through the omv-ha mail lane
   (verified 2026-12-10 via respond.io's Viber docs — that is the
   documented direct-application address). The help.viber.com Zendesk
   form is consumer support — wrong lane, do not use. Never fabricates
   business facts; the package is the source. First submission sent
   2026-12-10; state in `~/.local/state/viber-application/state.json`.
3. `viber_apply.py watch` — mailbox poll for replies from viber.com /
   rakuten domains; on hit, extracts the commercial terms and alerts
   Telegram #ops with the exact decision the owner must make.
4. The day a bot exists: `viber_phone_capture.py` (viber-bot-ops) pulls
   the token off the phone unattended — already built.

## Cost-rule note

Applying is free. Do NOT sign/pay anything programmatically — the alert
stops the pipeline for the owner's decision per the cost rule.
