# Inbox intent triage (unread DMs → Telegram intel alert)

The `inbox-snapshot` beat (every 6h at :15) snapshots unread DM threads
across every connected platform and classifies each thread's intent —
so a real sales question surfaces in Telegram instead of sitting unread.

## What you get

- One consolidated **Telegram `#intel` alert** per snapshot batch listing
  only threads classified `business` or `question`. Personal, spam, and
  greeting threads are stored silently — no alert noise.
- Per-thread intent on every `inbox_snapshots` row (`meta.intent`) and in
  the `unread_conversations` entries the lead-pulse report consumes.

## How it decides

- Each unread preview runs through the shared `detect_intent()` chain
  (DMR → CF Workers AI → keyword fallback → `business` / `personal` /
  `question` / `spam` / `greeting`). Classify timeout is 20s; failures
  record `unknown`.
- A thread whose `last_activity_at` did not change since the previous
  snapshot keeps its prior intent — no re-classification churn.
- At most 12 new threads are classified per batch; the rest wait for the
  next sweep.

## Ops check (optional)

```bash
python3 .devin/skills/inbox-triage-ops/scripts/inbox_triage_report.py
```

Prints the last batch status (ARMED when a snapshot is <8h old), the
latest snapshot rows with their intents, and the hot business/question
threads. See `inbox-triage-ops` SKILL.md for tuning constants.

## Tuning

All knobs live as module constants in
`app/services/inbox_snapshot.py`: `_ALERT_INTENTS`,
`_MAX_CLASSIFY_PER_BATCH`, `_CLASSIFY_TIMEOUT_S`,
`_TRIAGE_LOOKBACK_DAYS`. Edit → `docker compose up -d --force-recreate
social-worker` (task code lives in the worker image).
