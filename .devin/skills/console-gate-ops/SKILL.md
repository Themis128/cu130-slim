# console-gate-ops — external-console gates that survive every session lane

The remaining `human:` gates in `.devin/BACKLOG.md` that are NOT session/
OAuth problems — they live behind third-party consoles, payments, or
physical-world steps. Each entry: current state, the automated lane that
exists, and the single owner action still required. Run
`scripts/console_gate_status.py` for a live re-check of the automatable
parts.

## Gate inventory (verified 2026-12-10)

| Gate | State | Automated lane | Owner step left |
|---|---|---|---|
| Docker Hub PAT (`DOCKERHUB_USERNAME`/`_TOKEN`) | no creds in env, native keychain empty, dockerhub MCP token invalid | `scripts/dockerhub_pat.py` mints a PAT via Hub API v2-beta the moment username+password (or existing PAT) are supplied — one command, writes `.env` | supply the Docker Hub password once (`--password-stdin`) or paste any existing PAT |
| GBP video verification (cloudless.gr) | video-only method offered; everything else automated | `gbp-phone-manager` skill + `scripts/gbp_video_prep.py` drive phone Chrome to the camera-ready wizard step | film >=30s LIVE on the phone at the business context and upload — pre-recorded video is rejected by Google |
| X API credits $0 | pay-per-use, no free tier since 2026-02 | `x-api-ops`/`x-content-ops` browser fallback keeps posting alive without API credits; free-credit incentive: $20 on first card+purchase, up to $50 auto-recharge match | add credits in the X Developer Console (card) |
| Fly.io billing (Mastercard *7569 declined $5.07) | Stripe failed-payment mail | none — Stripe dashboard only | update card at fly.io dashboard or let apps suspend |
| Meta billing / WhatsApp payment method | informational — estate deliberately runs WITHOUT a card (whatsapp-cost-guard blocks paid sends; 1k free service msgs/mo + FEP window still work) | `whatsapp-cost-guard` enforces zero-cost sends | none unless paid sends are ever wanted |
| ubuntu_pro | RESOLVED — `pro status` shows attached, "Ubuntu Pro - free personal subscription", esm-apps+esm-infra enabled | n/a | — |
| TG_API_ID/HASH | RESOLVED — creds in `.env`, telegram-archive syncing | n/a | — |
| Second Gmail `themis.baltzakis@gmail.com` | RESOLVED — `GMAIL_REFRESH_TOKEN_THEMIS_BALTZAKIS_GMAIL_COM` refreshes (gmail.modify), 90d platform-triage scan clean (12 msgs, all security alerts) | `gmail-platform-triage --token-key` | — |
| n8n owner login | RESOLVED 2026-12-10 — port-forward restart + JWT-secret-drift re-mint (n8n-cloudless SKILL.md) | n8n MCP live | — |
| greptile MCP OAuth | RESOLVED — `get_me` returns cloudless-gr org ADMIN | n/a | — |
| Viber | application submitted 2026-12-10 to cecile.tizon@viber.com; `viber_apply.py watch` cron armed (IMAP host fix in #3415) | watch hits -> TG #ops alert | owner yes/no on Rakuten commercial terms when reply lands |
| RAM upgrade (Legion 5 Pro 82RF) | host ~3.7-4.7GB free, vsock flaps | host-gates-ops monitors | hardware purchase |
| Member DP / Matched Audiences / content-mix decisions | LinkedIn portal gates | `member_dp_probe.py`, `linkedin-portal-gates-ops` | product decisions only |

## Tools

- `scripts/dockerhub_pat.py` — mint/rotate a Docker Hub PAT (Hub API
  v2-beta: `/v2/auth/token` → `/v2/access-tokens`), writes
  `DOCKERHUB_USERNAME`/`DOCKERHUB_TOKEN` to `.env`. `--check` verifies
  existing creds; `--password-stdin` for the one-time password supply.
- `scripts/gbp_verify_options.py` — authoritative verification-method
  census: tries the My Business Verifications API lane
  (`fetchVerificationOptions`, needs `GBP_ACCESS_TOKEN` +
  `GBP_LOCATION_NAME` in .env), then drives phone Chrome to the wizard
  and classifies every offered method (video/email/sms/phone/postcard).
  If a non-video method ever appears it prints the drive path; PINs land
  via mail-code-fetch (email) or ADB SMS (sms/phone). Snapshot:
  `~/.local/state/gbp-verify-options.json`.
- `scripts/gbp_video_prep.py` — phone-Chrome CDP drive to the GBP
  verify wizard's video step (`--status` reports current step). Pair
  with `~/.config/devin/skills/gbp-phone-manager` for the full flow.
- `scripts/console_gate_status.py` — one-shot live status of every gate
  above that has a checkable signal (pro attach, TG creds, gmail token
  refresh, dockerhub env, n8n health, viber watch state).

## Rules

- Never print or commit secrets — PATs/tokens go to `.env` (chmod 600)
  or the SocialAuto secret store only.
- Card/payment steps are owner-only by definition; the skill's job is to
  make everything AROUND them automatic so the owner step is seconds.
- GBP video must be filmed live on the phone — do not attempt to
  automate the camera or upload a file; Google rejects it.
- `scripts/gbp_unblock.py` — domain-ownership attack on the video gate:
  checks Search Console for a verified `cloudless.gr` domain property
  (phone-Chrome CDP), and `--add-txt <token>` writes the google-site-
  verification TXT record via the Cloudflare API. A verified domain can
  flip GBP's fetchVerificationOptions to AUTO/website methods — re-run
  gbp_verify_options.py after. If still video-only, only the live
  on-site shoot remains (physically non-automatable: Google requires
  in-app recording at the premises).
