# celery-beat RotatingPhaseSchedule pickle crash-loop — resolved 2026-12-10

- #3348's `RotatingPhaseSchedule` broke celery-beat on host reboot: celery's
  stock `schedule.__reduce__` rebuilds via `(run_every, relative, nowfun)` —
  wrong signature for the subclass → TypeError on unpickle →
  PersistentScheduler shelve crash-loop. (This is why `docker exec celery-beat
  python -c "import celery_app"` OOM'd earlier — actually beat was crash-looping
  on shelve load, not just memory.)
- Two competing fixes raced: #3354 (devin bot, `__reduce__` in schedules.py)
  merged 10:00Z. #3355 (owner) had the same fix + a pickle-roundtrip
  regression test — I squashed-rebuilt it to master + test-only
  (`967c25ef5` on `fix/beat-rotating-schedule-pickle`, pytest 9/9 + ruff clean)
  and it merged 10:29Z. Both production fix and regression test are on master.
- #3360 (serena session memories commit) merged 10:39Z; zero open PRs.
- Sweep pattern proven again: when two lanes fix the same bug, keep the one
  with tests — rebuild the loser to test-only rather than close it.
