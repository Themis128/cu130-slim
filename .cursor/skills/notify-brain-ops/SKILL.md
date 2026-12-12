---
name: notify-brain-ops
description: The notification front-end of the meta-brain — a deterministic 30-min ingest sweep (WSL cron) that reads every notification surface (ops_incidents, ntfy topics, Gmail watch estate, cloudless.gr domain-mail watches, report-delivery watcher; Slack/Telegram/Gmail-archive covered transitively via the ops_incidents chain), fingerprint-dedupes findings, routes each to its owning skill lane via the ntfy-triage ROUTES table, and stages NEW actionable items into the serena meta-brain-ledger. The meta-brain tick then triages and delegates them. Covers notify_ingest.py, notify_brain_status.py, and the liveness table. Use when asking "did the notification sweep run", "why didn't alert X reach the brain", when adding a new watch surface, or when staged items look wrong.
---

# notify-brain ops

Owner directive (memory `notification-channels`): every notification channel
must be CHECKED and ACTED on — silence is a failure mode. This skill is the
deterministic front-end that makes that true for the meta-brain: it converts
alert surfaces into ledger items. It never fixes, restarts, or alerts —
staging is the job; the meta-brain tick triages and delegates.

## Position in the mesh (read before changing)

```
alert producers → telegram_channel_messages (archive) → telegram-incidents-ingest
                  → ops_incidents → ops-agent-sweep (5min: RCA + whitelisted reruns)
                                          │
ntfy topics ──────┐                       │
gmail watches ────┤   notify_ingest.py    │   (*/30 cron, WSL)
domain-mail    ───┤   fingerprint dedup   │
report/watchers ──┘          │            │
                             ▼            ▼
                    meta-brain-ledger (add-only ### notify-* items)
                             │
                    MetaBrainTick (2h) — triage → delegate → escalate
```

- ops-agent owns the incident FIRST HOUR (DMR RCA + `ALLOWED_RERUN_TASKS`).
  The ingest stages only what is beyond that surface: `escalated` incidents,
  open-incident pile-ups (sweep wedged), open ntfy clusters, and dead
  watcher lanes.
- The meta-brain owns triage + delegation of the staged items per its
  normal contract — a staged `lane:` is a ROUTES-table hint, the brain
  verifies it still fits before delegating.

## Files

- `scripts/notify_ingest.py` — the sweep. Surfaces:
  1. `docker exec social-api ops_incident.py list --status escalated|open`
     (escalated always stage; open >60min or >=10 rows = sweep suspect)
  2. `ntfy_triage.py digest --days 1 --open-only --json` (open clusters)
  3. liveness table — state-file mtimes for the Windows gmail-watch estate
     (`/mnt/c/.../gmail-telegram-watch/scripts/`), mail-pipeline probe,
     and report-delivery-watch state dir
  - Dedup: `~/.local/state/notify-brain/seen.json`; run summary:
    `last-ingest.json`; heartbeat: `~/logs/notify-ingest.log` (one line
    EVERY run — the memory-floor lesson: silent logs read as dead).
  - `--dry-run` prints what would be staged; `--json` for machines.
  - Stages at most `MAX_STAGE_PER_RUN` (8) items per run — storms get
    trickled, never dropped (fps persist).
- `scripts/notify_brain_status.py` — ARMED/STALE/DEAD verdict
  (cron armed + last-ingest freshness), `--json`, `--alert` (TG #ops).

## Cron

```
*/30 * * * * cd ~/cu130-slim && flock -n /tmp/notify_ingest.lock \
  python3 .devin/skills/notify-brain-ops/scripts/notify_ingest.py \
  >> ~/logs/notify-ingest-cron.log 2>&1
```

The script itself also heartbeats to `~/logs/notify-ingest.log` every run,
so a silent log = cron dead, not "nothing found".

## Adding a new watch surface

1. If it already lands in telegram_channel_messages / ops_incidents — done,
   surface 1 covers it. Nothing to add.
2. If it is a new watcher with a state file/log — add a row to `LIVENESS`
   in notify_ingest.py: `(id, path, max_age_min, lane, note)`. Use ~3x the
   watcher's cadence as the staleness limit.
3. If it is a genuinely new data source — add a `surface_*()` function and
   register it in `main()`. Keep findings small: id, title, lane, evidence.

## Traps

- Never rewrite ledger items — the brain owns state. Ingest appends only.
- `docker exec social-api` failing means the whole incident chain is blind —
  that stages a `social-stack-ops` item, not a retry loop.
- `/mnt/c` paths vanish during WSL/distro flaps — liveness entries then
  report "missing"; the evidence string tells the brain to verify the
  mount before delegating a repair.
- Dedup is on fingerprint of (surface, id, title). If you rename an item's
  title it re-stages once — acceptable; do not "fix" by deleting seen.json
  (you lose all dedup, not just the one).
- Encoding is explicit everywhere (PR #3643): every `read_text`/
  `write_text`/`open` passes `encoding="utf-8"` and `main()` reconfigures
  stdout to utf-8 — Windows Python defaults to cp1252 and dies on the
  non-ASCII ledger and on emoji in alert titles. Keep it that way if you
  add file or print calls; the script must survive running under either
  interpreter.
- Staging is throttled, not instant: at most `MAX_STAGE_PER_RUN` (8) new
  items per run, so a fresh signature can sit `[found]` for a few runs
  while older findings drain. That's the trickle working — don't "fix"
  it by raising the cap; floods drown the tick's delegation budget.
- Staged `### notify-*` blocks are transient: the brain closes/rewrites
  them during triage, so a vanished block means consumed, not lost.
  Check the ledger's `state:` flip or the tick log before concluding the
  ingest dropped something.
