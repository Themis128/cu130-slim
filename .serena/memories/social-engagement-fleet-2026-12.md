
## INCIDENT 2026-12-10 ~12:20 — celery-beat down ~1h+
RotatingPhaseSchedule bad-pickle crash-loop (image predated PR #3354
__reduce__ fix) — ALL celery beat tasks were dead, not just engagement.
Fixed live via docker cp schedules.py + shelve reset; see
bluesky-engagement-lane-2026-12.md for details. Beat healthy again,
sending due tasks. Watch for recurrence until image rebuild.
