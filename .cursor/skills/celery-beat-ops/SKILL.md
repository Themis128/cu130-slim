---
name: celery-beat-ops
description: >
  celery-beat scheduler health for the SocialAuto stack — crash-loop
  detection (shelve pickle corruption, volume permission errors), the
  PersistentScheduler shelve repair runbook, due-task dispatch
  verification, and the __reduce__ guard for custom celery schedule
  subclasses. Use when beat schedules stop firing, after host/Docker
  restarts, when celery-beat shows CRITICAL/TypeError/Permission denied
  in logs, or before/after deploying worker schedule changes.
  Tools: scripts/beat_doctor.py, scripts/beat_shelve_repair.py,
  scripts/schedule_pickle_guard.py.
---

# Celery Beat Ops — scheduler-side health

Companion to `celery-delivery-ops` (which covers task delivery
send_task → worker pickup). This skill covers the OTHER half: the beat
scheduler itself — is it alive, is its persisted shelve loadable, are
due tasks actually being sent.

Origin: 2026-12-10 outage — ~5h dead window (all ~145 beat schedules)
from two stacked defects: a named-volume permission error
(`_gdbm.error [Errno 13]`) and `RotatingPhaseSchedule` inheriting
celery's broken-for-subclasses `__reduce__` → `TypeError: '<' not
supported between datetime.timedelta and int` on every shelve load.
Full incident: serena memory `celery-beat-outage-2026-12-10-pickle-and-volume`.

## The three failure signatures

| Signature in `docker logs celery-beat` | Cause | Fix |
|---|---|---|
| `_gdbm.error` / `Permission denied` on `/var/lib/celerybeat/celerybeat-schedule` | named volume root-owned, beat runs as uid 1001 `app` | `beat_shelve_repair.py` (chowns volume) — durable fix is the Dockerfile `mkdir+chown` (PR #3356) |
| `TypeError: '<' not supported between instances of 'datetime.timedelta' and 'int'` | custom `celery.schedules` subclass missing `__reduce__` → shelve unpickles with wrong ctor args | fix the class (see guard below), clear shelve, redeploy image |
| Container `Restarting`/`Exited` with no CRITICAL lines | OOM, image missing, compose drift | `social-stack-ops` / `stack-doctor` territory |

**Silent-failure rule**: beat downtime produces NO alerts — daily
reports just never run. `beat_doctor.py` is the check; run it after any
host reboot, Docker Desktop restart, or worker-image deploy.

## Tools

### `scripts/beat_doctor.py` — read-only diagnostic (exit 1 on FAIL)

```bash
python3 .devin/skills/celery-beat-ops/scripts/beat_doctor.py
```

Checks, in order:

1. `celery-beat` container state, `RestartCount`, health status.
2. Last-10min log scan for `CRITICAL`/`TypeError`/`Permission denied`/
   `_gdbm.error` and the most recent `Scheduler: Sending due task` line
   (proves the dispatch loop is actually firing).
3. `__reduce__` presence in the RUNNING container's
   `app/worker/schedules.py` (hot-patches and stale images both show up).
4. Shelve file in the `celerybeat-state` volume: exists, size, owner uid
   (must be 1001), and a real unpickle test — opens the shelve inside the
   backend image and forces `entries` to deserialize (this is the exact
   operation that crash-loops beat).
5. Local image digest vs remote `:social-backend-latest` (deploy lag —
   informational WARN, not FAIL).

### `scripts/beat_shelve_repair.py` — guarded shelve reset

```bash
python3 .devin/skills/celery-beat-ops/scripts/beat_shelve_repair.py --yes
```

Refuses to run unless beat is unhealthy or the shelve fails to load
(`--force` overrides). Then: `docker stop celery-beat` → delete
`celerybeat-schedule*` in the volume via a root helper container →
`chown -R 1001:1001` → `docker start` → wait for healthy → re-verify
logs + shelve load. Safe by design: `ScheduleEntry.last_run_at`
defaults to now, so cleared entries re-arm at their next slot — no
catch-up burst of missed tasks.

### `scripts/schedule_pickle_guard.py` — CI/pre-commit guard

```bash
python3 .devin/skills/celery-beat-ops/scripts/schedule_pickle_guard.py \
    social-automation/backend
```

AST-scans `app/worker/**/*.py` for classes subclassing celery's
`schedule`/`crontab`/`BaseSchedule`. Any custom subclass MUST define
`__reduce__` (inherited ones from repo classes that define it are OK).
Exit 1 with `file:line` on violations. Zero deps, runs anywhere python3
exists — wire into CI or run before pushing schedule changes.

## The rule that caused the outage

**ANY custom `celery.schedules` subclass MUST override `__reduce__`.**
`PersistentScheduler` pickles every schedule entry into the shelve on
every sync; celery's stock `schedule.__reduce__` returns
`(type(self), (self.run_every, self.relative, self.nowfun))` which does
NOT match subclass ctor signatures. Unit tests never catch this — the
failure only appears on shelve LOAD after a restart. The pickle
round-trip test in `tests/unit/test_rotating_schedule.py` is the
pattern to copy for new schedule classes.

## Deploy-lag caution

`stack-image-sync` (cron `*/30`) recreates containers when the remote
image digest drifts. A recreate onto a pre-fix image re-poisons the
shelve — if beat crash-loops right after a sync tick, check
`docker inspect celery-beat --format '{{.Image}}'` vs
`docker manifest inspect ghcr.io/themis128/cu130-slim:social-backend-latest`
and `.deploy.lock` (a held lock skips sync ticks). Hot-patch bridge:
`docker cp` the fixed `schedules.py` into the container + clear the
shelve + restart — buys time until the fixed image lands.
