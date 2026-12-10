# beat-health-watch cron + beat_doctor gdbm fix (2026-12-10)

## What was added
- `home-ops/scripts/beat-health-watch.py` — cron `*/20 * * * *` on the WSL host; runs `beat_doctor.py` from the cu130-slim checkout, deduped Telegram #ops alerts per failure signature (6h realert), auto-clears on recovery. Log: `~/logs/beat-health-watch.log`. Committed home-ops `main`.
- Covers the silent celery-beat death class (see `celery-beat-pickle-crashloop-2026-12-10`).

## beat_doctor.py false-positive bug (PR #3386)
- `check_shelve()` opened the LIVE shelve via `shelve.open(flag='r')` — celery-beat holds an exclusive gdbm lock, so the probe always failed with `_gdbm.error [Errno 11]` while beat was perfectly healthy. First watcher run paged a false P2.
- Fix: probe a sorted `/tmp` copy of `celerybeat-schedule*` (excluding .bak/.dat/.dir/.pag siblings) instead of the live file. Verified: `unpickle OK`, `RESULT: PASS-WITH-WARNINGS`.
- Until #3386 merges AND the local checkout pulls, the watcher will keep reporting the stale signature — expected, self-resolves.

## Ops notes
- Telegram correction sent (P3) after the false-positive alert.
- Watch for `image: local != remote :latest` warning in doctor output — deploy lag indicator, not a failure.
