# report-delivery-ops

Detect and repair **missing** scheduled report emails to
`tbaltzakis@cloudless.gr` — the complement to `report-watch.py`
(home-ops), which alerts on failures *inside* reports that did arrive.

## Why this exists

2026-11-12: the daily batch partially vanished — the n8n
`socialauto-daily-slack-digest` workflow died on an `onError` node
(`List IntraVox Pages`, fixed same day) and the strategy-brief / ops-health
notebook emails never landed. Nothing alerted because every existing
watcher only inspects mail that *exists*.

## What it checks

`scripts/report_delivery_watch.py` reads the last 10 days of INBOX over
IMAP (omv-ha dovecot, creds `MAIL_TBALTZAKIS_PASSWORD` /
`MAILBOX_PASSWORD` in `cu130-slim/.env`) and matches subjects against the
`REPORTS` registry, which mirrors the live beat schedule in
`social-automation/backend/app/worker/celery_app.py`:

| key | subject pattern | cadence |
|---|---|---|
| `socialauto_daily` | `your SocialAuto daily` | daily + Mon weekly + 1st monthly rollup (count-based) |
| `strategy_brief` | `[SocialAuto] Strategy brief` | daily ~09:00 |
| `ops_health` | `[SocialAuto] Ops health` | daily ~09:15 |
| `monetization` | `SocialAuto monetization report` | daily |
| `promo_scan` | `Free-promo scan` | daily |
| `linkedin_ads` | `LinkedIn ad report` | **retired 2026-12-06** — BF 2026 campaign completed 2026-12-03, final sent; re-add when a campaign launches |
| `omv_health` | `[omv]` / pending-config / HEARTBEAT | freshness ≤3d |

When a report is missing past its `due_hour` the script **auto-resends
once per day** via `celery_app.send_task(...)` inside
`social-worker-default`, then TG-alerts `#ops` only if it's still missing
on a later pass (state: `~/.local/state/report-delivery-watch/state.json`,
deduped per spec per day, 14-day prune).

## Usage

```bash
python3 .devin/skills/report-delivery-ops/scripts/nbreport_status.py                 # Redis nbreport:* truth per notebook
python3 .devin/skills/report-delivery-ops/scripts/report_delivery_watch.py --status   # table only
python3 .devin/skills/report-delivery-ops/scripts/report_delivery_watch.py           # check + resend + alert
python3 .devin/skills/report-delivery-ops/scripts/report_delivery_watch.py --resend   # force resend pass
```

Cron (user crontab, host is EET): `45 10,14,20 * * *` — after the ~10:15
morning batch, midday stragglers, and an evening final pass.

## Gotchas

- `send_daily_slack_digest` is normally triggered by the **n8n** workflow,
  not beat (double-post guard). The resend path calls the celery task
  directly — it produces the same email; only use it when the email is
  actually missing.
- Notebook reports (`run_notebook_report`) take several minutes
  (papermill) — a resend-queued status is not proof of delivery; the next
  cron pass confirms.
- If a resend keeps failing, check `docker logs social-worker-default`
  for the task and the email provider path (`EMAIL_PROVIDER`, SMTP) —
  a send-side outage makes every report "missing".
- Keep `REPORTS` in sync with `celery_app.py` beat entries and the n8n
  daily-digest workflow; stale entries cause false MISSING alerts.
- **Throwaway report containers carry stale env** (verified 2026-11-16):
  a `docker run --env-file .env` snapshot taken BEFORE a credential
  rotation (e.g. pgrotate ~12:37 that day) keeps the old
  `REDIS_URL`/password forever → `[gpu-arbiter] Redis unreachable
  (AuthenticationError) — DMR unserialized` all run + ComfyUI
  `invalid username-password pair` (same stale-env class). Workers and
  social-api pick up the fresh env on restart and are fine — only
  long-lived throwaway containers drift. Always launch report
  containers with `--env-file` pointed at the LIVE `.env`, or recreate
  them after any rotation; `social-api` `redis ping` is the canary.
- Stale `nbreport:running:<nb>:<day>` Redis keys wedge re-runs after a
  worker death — PR #2039 added owner/liveness steal; verify the lock
  before clearing manually (`nbreport:done:*` marks delivered).
- `nbreport_status.py` reads the Redis dedupe keys directly — the fastest
  "did the report pipeline even run" check. No keys at all = beat/worker
  never dispatched (check celery-beat first); `running` with no `done`/`sent`
  >30min = wedged kernel. Complements the IMAP check: Redis proves the task
  ran, IMAP proves the email landed.
- **Dedupe fail-closed + bounded self-heal** (PR #2362): when the Redis
  dedupe lock is unavailable, `send=True` report tasks skip delivery
  (a duplicate email is worse than a missed one) AND re-queue themselves
  up to 6 times, 10 min apart (`_dedupe_retries` kwarg on
  `run_lead_pulse`/`run_attribution_digest`/`run_content_weekly`/
  `run_funnel_monthly`/`run_notebook_report`). A `dedupe-unavailable`
  skip in logs is therefore not final — the requeued copy retries after
  Redis recovers; only after 6 attempts does the watcher's daily resend
  remain the last resort.

## Duplicate reports (per-team fanout) — the other half

This skill's watcher covers MISSING reports; the opposite failure is the
same report arriving N times. Root cause pattern verified 2026-12-03:

Every per-team report iterates `select(Team)` and emails the configured
mailbox once per team passing its active-account gate (daily digest:
`connected_accounts>0 or impressions>0`; strategy brief/monetization:
`>=1 status='active'` social_account). A second "team" with an active
account = a second copy of every report.

The DB held ~255 teams (mostly E2E junk) but only `Admin User's Team`
emailed — because the same TikTok account
(`-0008cAvjhaTErZRUzxvdAoPYUhtsa38lg-5`) was connected under BOTH it and
the real `Baltzakis Themistoklis's Team` (an E2E/re-auth mis-bind created
the row a day later).

Diagnose: `scripts/report_fanout.py` — prints each team's gate inputs +
duplicate account binds (active-only and all-status views).

Fix: revoke the duplicate account row under the non-canonical team —
team drops to 0 active accounts → both report gates skip it:

    UPDATE social_accounts SET status='revoked' WHERE id='<dup row>';

Alternative policy if the team itself should die: merge accounts/posts
into the canonical team, or add a per-team report opt-out (none exists —
gates are account-count only, as of 2026-12-03).
