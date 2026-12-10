
## INCIDENT 2026-12-10 ~12:20 — celery-beat crash-loop (fixed live)
- Symptom: celery-beat restart-looping, ZERO beat tasks firing
  (incl. engagement-ingest-bsky-feed). Host Docker Desktop flapped twice.
- Root cause: beat shelve held RotatingPhaseSchedule pickles made with
  the STOCK schedule.__reduce__ (run_every timedelta) — the fixed
  __reduce__ (PR #3354) was merged but the running image predated it.
  Every boot wrote bad pickles then crashed unpickling them:
  "TypeError: '<' not supported between timedelta and int" at
  schedules.py:48.
- Fix applied live: docker cp master's schedules.py into celery-beat
  + rm /var/lib/celerybeat/celerybeat-schedule + restart → healthy,
  sending due tasks. NOTE: docker cp into a RESTARTING container
  silently doesn't land — verify with grep after cp.
- Permanent fix lands when the social-backend image rebuilds with
  #3354; until then any celery-beat recreate loses the patch (image
  still lacks __reduce__) — watch for recurrence.
- Celery beat schedule shelve is now on a named volume
  (/var/lib/celerybeat) per PR #3351.
