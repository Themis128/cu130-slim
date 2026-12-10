# Viber chatbot application — submitted 2026-12-10

## What happened
- Verified channel (respond.io Viber docs): direct email to **cecile.tizon@viber.com** — the documented Rakuten Viber team address for bot applications. The help.viber.com Zendesk form is consumer support — WRONG lane, do not use.
- Application inquiry SENT live via omv-ha mail (send-mail.py → postfix :587 → Resend): From tbaltzakis@cloudless.gr, subject "Viber chatbot application — cloudless.gr", body = business identity + use case + request for qualification steps/license fee/terms. SMTP accepted (SUCCESS); Sent-copy IMAP save timed out — cosmetic only.
- State recorded: `~/.local/state/viber-application/state.json` {submitted, channel:email}.
- `viber_apply.py watch` cron armed */30 → polls INBOX for viber/rakuten senders, TG #ops alert on hit (deduped via state.alerted).
- `viber_apply.py submit` rewritten (PR #3408, merged): real email lane via send-mail.py, MAILBOX_PASSWORD falls back to .env SMTP_PASSWORD, records state.
- forbusiness.viber.com "Talk to us" is a JS quiz funnel, not a form — not the application channel.

## Fix 2026-12-10 (PR #3410)
- watch() was dead on arrival: cron docker-execs the script INSIDE social-api, but it shelled out to `docker exec social-api` — no docker binary in-container → every */30 poll died `[Errno 2]`. Confirmed in ~/logs/viber_watch.log.
- Fixed: IMAP scan runs in-process via sys.executable; alerting falls back to TG Bot API (TG_BOT_TOKEN+TG_CH_OPS in container env); state at /tmp in-container (`/.dockerenv` detect). Verified live → HITS:0.
- Lesson: any cron that docker-execs a script must not assume the docker CLI exists inside the container — check `/.dockerenv`.

## Commercial facts (verified)
- Post-2024-02-05: bots only via Rakuten Viber team or verified official partners; license fee + contract required.
- Partner route example (SMSBAT): €9.99 validation + €70 registration + €300 deposit — owner decision territory.
- Welcome + 24h-session messages free; chatbot-INITIATED messages paid.
- Cost rule: never sign/pay programmatically — pipeline stops at owner yes/no.

## When Rakuten replies
1. `viber_apply.py watch` fires TG #ops with terms → owner decides.
2. If approved: contract sign (human) → bot token → `viber_phone_capture.py` pulls token off phone (already built in viber-bot-ops).
