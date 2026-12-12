---
name: inbox-triage-ops
description: Inbound DM semantic triage — the layer that answers "is this unread message a hot lead?" across Messenger/personal-Messenger/IG/WhatsApp. `inbox_snapshot.capture()` (6h beat + inline lead-pulse capture) intent-classifies every unread conversation's preview via the existing `detect_intent()` chain (DMR primary, CF Workers AI fallback, keywords last), persists the verdict in `InboxSnapshot.meta.intent`, carries prior intents forward when a thread's `last_activity_at` is unchanged (persisted dedup — LLM only fires on NEW activity), and raises ONE consolidated Telegram #intel alert per batch for business/question threads. Covers the triage constants, the dedup/lookback mechanics, the `intent` field in `latest_summary.unread_conversations` (lead-pulse report), and `scripts/inbox_triage_report.py` (freshness verdict + intent distribution + hot threads). Use when asking "did triage run", "why no #intel alert", "who asked for a quote", when tuning alert thresholds, or when unread counts look triaged wrong.
---

# inbox-triage ops

The semantic layer on top of the unified inbox. Pollers detect `unread`
and auto-reply generically; this lane decides *what the message means* and
escalates leads. Built inside the existing 6h snapshot — no new worker,
no new queue.

## Position in the mesh (read before changing)

```
platform pollers (messenger queue, ~2-3min) ──┐
                                              ▼
unified inbox fetchers ──► inbox_snapshot.capture()  (6h beat +
                                              │      lead-pulse inline)
                    per unread conv: detect_intent(preview)
                    DMR (local, free) → CF Workers AI → keywords
                                              │
                          meta.intent persisted per row
                          prior intent carried forward when
                          last_activity_at unchanged
                                              │
                    business/question ──► ONE #intel TG alert/batch
                                              │
                    latest_summary.unread_conversations[].intent
                                              ▼
                                   lead-pulse daily report
```

## Where the code lives

- `social-automation/backend/app/services/inbox_snapshot.py`
  - `capture()` — fetch → classify unread previews → persist batch →
    one consolidated alert.
  - `_prior_triage()` — newest (last_activity_at, intent) per
    (platform, account, thread) over a 30d lookback; the dedup store.
  - `_classify_preview()` — `detect_intent` under a 20s
    `asyncio.wait_for`; returns `"unknown"` on any failure — triage can
    never break a capture.
  - `_alert_new_inbound()` — one `send_telegram_alert("intel", …)`
    summarizing up to 5 threads.
  - `latest_summary()` — `unread_conversations` rows now carry `intent`.
- `app/services/messenger_chatbot.py::detect_intent` — the classifier.
  Emits `business|personal|question|spam|greeting` (`unknown` here only).
- `app/services/slack_notifications.py::send_telegram_alert` — severities
  `critical|ops|intel|digest`; triage uses `intel` (P3 channel).

## Tuning knobs (module constants)

| Constant | Default | Effect |
|---|---|---|
| `_ALERT_INTENTS` | `{business, question}` | intents that trigger #intel |
| `_MAX_CLASSIFY_PER_BATCH` | `12` | LLM-call cap per capture — overflow threads just don't get an intent this run |
| `_CLASSIFY_TIMEOUT_S` | `20.0` | per-message timeout on the whole DMR→CF chain |
| `_TRIAGE_LOOKBACK_DAYS` | `30` | how far back `_prior_triage` reads for dedup |

Cost note: DMR is local/free; CF Workers AI is the only paid hop and only
fires when DMR can't classify. Cap keeps worst case at 12 CF calls/batch.

## Ops tool

```
python3 .devin/skills/inbox-triage-ops/scripts/inbox_triage_report.py
python3 .../inbox_triage_report.py --watch   # ARMED/STALE/DEAD one-liner
python3 .../inbox_triage_report.py --json    # machine output
python3 .../inbox_triage_report.py --hours 48 --limit 30
```

- `--watch` exits 0 ARMED (last batch ≤7h), 1 STALE/DEAD — wire into
  notify-brain LIVENESS or a watcher if triage freshness must be proven.
- Report shows: batch age, intent distribution, unread-but-untriaged rows
  (classifier cap hit or 'unknown'), hot threads with previews.

## Verification after changes

- `docker logs social-worker-default | grep "inbox snapshot"` — capture
  logs `triaged=N alerts=M` per batch.
- Force one capture:
  `docker exec social-worker-default python -c "from app.worker.celery_app import celery_app; print(celery_app.send_task('app.worker.tasks.inbox_snapshot.run_inbox_snapshot').id)"`
  (beat entry `inbox-snapshot`: `crontab(minute=15, hour="*/6")`).
- `inbox_triage_report.py` — intent distribution should be non-empty;
  `unread_untriaged` >0 means cap hit or classifier failures (check
  `inbox intent classify failed` debug logs).

## Traps

- **Dedup is `last_activity_at`-keyed, not read-state-keyed** — a thread
  re-triages only when new activity lands. Marking a thread read does NOT
  re-classify; that's intended (no preview change, no spend).
- **`unknown` rows carry an intent too** — they don't re-classify next
  batch unless activity moves. If the classifier was down for a batch,
  those threads stay `unknown` until someone messages again. To force a
  re-triage, delete the intent: psql `UPDATE inbox_snapshots SET
  meta=meta-'intent' WHERE meta->>'intent'='unknown';`
- **Alerts fire once per NEW activity** — same thread with 3 new messages
  between batches still = one line in the consolidated alert.
- E2EE threads have `preview=None` — never classified (nothing to read).
- `detect_intent` signature is positional `(message, cf_token,
  cf_account, dmr_url)` — `get_settings` lives in `app.core.config`
  (NOT `app.config`); DMR default `http://host.docker.internal:12435`.
- CI ruff is pinned `0.4.3` vs local `0.15.x` — they disagree on grouping
  in-function deferred imports; keep triage imports at module top level.
