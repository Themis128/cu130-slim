---
name: whatsapp-cost-guard
description: >
  Zero-cost-by-design enforcement for WhatsApp Cloud API sends — verified
  Meta pricing research 2026-12-10: non-template messages inside the 24h
  service window are FREE; utility templates in-window FREE since
  2025-07-01; template messages outside the window are PAID per-message
  (category x country rate). The estate runs WITHOUT a payment method
  deliberately (owner cost rule). This skill's gate classifies every
  outbound send, routes to free lanes first, and hard-blocks paid sends
  unless explicitly owner-approved. Use before adding any WhatsApp send
  path, when sends fail with payment/billing errors, or when the billing
  watcher fires. Tool: scripts/wa_cost_guard.py.
---

# WhatsApp cost guard — zero-cost operation is the design, not a gap

## Verified pricing facts (Meta docs, researched 2026-12-10)

- Non-template messages (text/image/etc) inside an open customer-service
  window: FREE (since 2024-11-01). Window = 24h after the user last
  messaged the business.
- Utility templates delivered inside an open window: FREE (since
  2025-07-01).
- Template messages outside any window: PAID per delivered message,
  rate = category x recipient country calling code.
- Free-entry-point window: messages within it free up to 7 days.

## What this means for the estate

- No payment method is REQUIRED to operate: everything the estate sends
  can be free if routed correctly. The meta-billing daily reminder is
  informational, not a gap — zero-cost is the deliberate design per the
  owner cost rule ("i dont want to pay money").
- Routing order for any outbound text:
  1. internal ops alerts → Telegram (always free)
  2. user-initiated threads → WhatsApp in-window replies (free)
  3. template sends → only inside windows, else hard-blocked

## The gate

`wa_cost_guard.py classify <phone>` — reports window state + whether a
template send would be free or paid right now.
`wa_cost_guard.py check-send <phone> <template|text>` — exit 0 free /
exit 3 would-cost-money (block) / exit 2 unknown-window (treat as paid).
Wire into any new WhatsApp send path BEFORE the API call.
