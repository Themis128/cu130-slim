# celery-beat-ops skill — tools shipped 2026-12-10 (PR #3373)

The `celery-beat-ops` skill (SKILL.md was committed untracked by a parallel agent) now has its three tools implemented, verified live, mirrored to `.cursor/skills/celery-beat-ops/`:

- `scripts/beat_doctor.py` — read-only diagnostic, exit 1 on FAIL. Checks: container state/restarts/health, crash signatures (CRITICAL/TypeError/Permission denied/_gdbm.error) + last 'Sending due task' in 10m logs, __reduce__ presence on custom schedule classes IN the running container, shelve ownership (uid 1001) + real unpickle test, image deploy lag (WARN only). Live result: PASS-WITH-WARNINGS.
- `scripts/beat_shelve_repair.py` — guarded shelve reset. Refuses unless beat unhealthy/crash-looping (--force overrides). Sequence: docker stop → delete celerybeat-schedule* + chown 1001:1001 via root helper container on social-backend image → docker start → wait healthy → verify dispatch. Safe: cleared entries re-arm at next slot, no catch-up burst.
- `scripts/schedule_pickle_guard.py` — zero-dep AST scan of app/worker/**/*.py; flags celery.schedules subclasses (schedule/crontab/solar/BaseSchedule) lacking __reduce__ in own body or via repo-class inheritance (fixpoint). Wired into .github/workflows/ruff-lint.yml as a step in the always-on `ruff` job — violations fail the required check.

## Gotchas discovered while building
- beat holds an EXCLUSIVE gdbm lock on /var/lib/celerybeat/celerybeat-schedule — any second opener gets `_gdbm.error [Errno 11] Resource temporarily unavailable`. Both shelve tests copy the file to /tmp inside the container first, then shelve.open the copy (same pickle path, no lock).
- celery's stock `schedule.__reduce__` is broken for subclasses (returns run_every/relative/nowfun ctor args); `crontab`/`solar` define their own working __reduce__. Guard flags all three base types conservatively.
- Volume: `socialauto-standalone_celerybeat-state` → /var/lib/celerybeat; beat runs as uid 1001 `app`.
- beat downtime is SILENT (no alerts — reports just never run). Run beat_doctor.py after host reboot, Docker Desktop restart, or worker-image deploy.
- Incident context: see `mem:celery-beat-rotating-schedule-incident-2026-12` and `mem:celery-beat-pickle-crashloop-2026-12-10`.
