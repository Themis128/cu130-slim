---
name: telegram-alert-ops
description: >
  Severity-routed Telegram alerting to private admin channels — the SRE
  doc pattern (route by severity+ownership, one critical fallback path,
  critical also lands in ops for a complete record). Four private
  channels: #critical 4389402878 (P1: consent lapse, api/bridge/DMR down),
  #ops 4429103353 (P2: token expiry, healer state changes, queue issues),
  #intel 4362141941 (P3: log_intel triage, datalake insights),
  #digest 4363123500 (P4: daily rollups). Tool: scripts/tg_alert.py —
  --status maps channels + bot state, --test sends to each, "<sev> <text>"
  one-shots. Runtime: send_telegram_alert(severity, text) in
  slack_notifications.py. Requires @Cloudless_newbot as admin on each
  channel (post permission) — Bot API can't post to non-member channels.
---

# Telegram Alert Ops

`tg_alert.py --status` — channel map + reachability
`tg_alert.py --test` — send a test to all 4
`tg_alert.py ops "msg"` — one-shot

Env overrides: `TG_CH_CRITICAL/OPS/INTEL/DIGEST` (in repo `.env`, `-100`-prefixed).

Per-cluster routing (2026-12-05): `_cluster()` resolves `ALERT_CLUSTER` env, else
hostname (`box*`→cluster-box, `omv*`/`pi*`→cluster-pi, else cluster-ws). Two
surfaces split by it:
- **Telegram**: `TG_CH_<CLUSTER>` env overrides the severity chat; unset →
  severity fallback keeps working. Live channels (created 2026-12-05, private
  broadcast, bot is scoped admin post/edit/invite/pin, owner = the
  `~/.local/share/telegram-archive/archive.session` user):
  `TG_CH_CLUSTER_BOX=-1005906372899`, `TG_CH_CLUSTER_PI=-1005972047385`,
  `TG_CH_CLUSTER_WS=-1005698594516` — set in repo `.env`, omv's
  `~/cu130-slim/.env` shim, and box1's `/etc/wmbox-watch.env`.
  Bots cannot create channels — user session created these via Telethon
  `channels.CreateChannelRequest` + `EditAdminRequest` (see
  `telegram-channel-ops`); verified end-to-end per-cluster delivery.
- **ntfy**: topic = `NTFY_ALERT_TOPIC` env, else `cloudless-<cluster>` — the
  `alert-relay` ntfy user has write on `cloudless-cluster-*` (wildcard grant).
  urllib UA is Cloudflare-403'd — sends use a browser UA.
Token order: `$TELEGRAM_BOT_TOKEN` env -> `TELEGRAM_BOT_TOKEN` in repo `.env`.
The live stack keeps the token encrypted in Postgres `social_accounts`
(`platform='telegram'`) — re-extract via `docker exec social-api` + Fernet
(`ENCRYPTION_KEY`) if `.env` ever goes stale.
Router: `app/services/slack_notifications.py::send_telegram_alert` — DB
token first, `TELEGRAM_BOT_TOKEN` env fallback when Postgres is unreachable
(passthrough wired in docker-compose worker-env + social-api), so P1
"api/db down" alerts still deliver during an outage.

Consumers: `gate-cdp-runner`, `meta_review_watch` (`.cursor` mirror),
`synigoros_status`, and the Windows `Docker WSL Integration Watchdog`
(`C:\Users\tbaltzakis\scripts\Watch-DockerWslIntegration.ps1` — sends via
pure PowerShell to #ops, reads the token from `C:\Users\tbaltzakis\cu130-slim\.env`).
