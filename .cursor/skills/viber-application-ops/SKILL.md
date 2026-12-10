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
   rakuten domains; on hit, runs `viber_terms.py reply` (must sit next
   to it — the */30 cron docker-cps BOTH scripts into social-api:/tmp)
   and alerts Telegram #ops with the quoted-vs-card EUR diff + verdict.
4. The day a bot exists: `viber_phone_capture.py` (viber-bot-ops) pulls
   the token off the phone unattended — already built.

## Cost-rule note

Applying is free. Do NOT sign/pay anything programmatically — the alert
stops the pipeline for the owner's decision per the cost rule.

## Commercial terms — researched 2026-12-10 (official rate card)

Source: forbusiness.viber.com/documents/chatbots.pdf + help.viber.com
commercial-model articles. Verified facts:

- **License fee: EUR 115/month** per chatbot (monthly billing).
- **Chatbot-initiated messages: per-recipient-country rate — Greece
  EUR 0.0173/message.** Only proactive outbound costs money.
- **Session messages FREE/unlimited** — any user message opens a 24h
  session; everything inside it is unbilled.
- **Welcome message FREE** (one-time, pre-subscription).
- Regulated verticals (credit/alcohol/gambling) +40% on per-message —
  NOT applicable to cloudless.gr (IT consultancy).
- Partner promo observed (SMSBAT rate card): EUR 100/mo locked until
  2027-12-31 if registered by 2027-01-01 — worth asking Rakuten about.

Decision math at ~30 initiated msgs/mo: ~EUR 115.52/month all-in.
Telegram bot + email already cover notifications free — proceed only
if the chatbot adds real UX value.

## Tool — scripts/viber_terms.py

- `card` — official rate card JSON
- `brief` — decision memo with cost model + verdict framework
- `reply` — fetch latest viber/rakuten INBOX mail, extract EUR figures,
  diff vs card, print verdict JSON (same IMAP creds as viber_apply watch)

When Rakuten replies: run `viber_terms.py reply`, compare amounts vs
card, present the brief + reply diff to the owner for the yes/no.
