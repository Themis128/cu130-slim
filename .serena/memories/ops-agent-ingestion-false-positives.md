# ops-agent ingestion false positives (2026-12-10)

Incident `[ops-agent/critical] container_unhealthy target=media-heal`
(15:35Z, cloudless-ops msg #15016) triaged as FALSE POSITIVE:

- The ops-agent ingested its OWN pinned "ops live-state" Telegram digest
  as a new incident (source=telegram-channel). The digest's log-triage
  JSON contained "unhealthy" (kubernetes-pods section) and "media-heal"
  (agent-workforce dark-workers section) — regex kind assignment glued
  them into container_unhealthy/media-heal.
- "media-heal" is a CELERY WORKER name (beat `media-heal-sweep`,
  crontab minute=55 every 6h), not a container. No docker container or
  k8s workload by that name exists.
- Verified live: all ~45 docker containers healthy, k8s pods fine
  (only stale li-scout-heal job Errors, cron self-heals — latest
  runs Completed).
- Auto-resolution: ops_incidents rows auto-resolve after 2h without
  new reports (RESOLVE_AFTER in app/services/ops_agent.py) — no manual
  close needed; recurrence_count=1 decays.

Pattern to remember: ops-agent alerts whose `title` IS the live-state
digest = self-ingestion noise. Check `docker ps`/`kubectl get pods -A`
before acting; the RCA's healthcheck guess was hallucinated from the
urllib one-liner pattern common to compose healthchecks.

## Real signal in same window — VERIFIED (not artifact)

Workforce report 09:57Z listed `media-heal`, `media-integrity`,
`linkedin-token-check` dark — accurate: celery-beat was down ~17h
(last evidence stamps ~22:2x-22:3xZ 12-09; whole compose stack
recreated 15:55Z 12-10, restarts=0). The 15:44Z analytics_sync stamp
was the incident's own manual dispatch, not the beat. Beat dispatching
normally post-restart.

Follow-up verify lane: `~/scripts/beat_dark_verify.py` cron */30 —
checks post-restart stamps 19:00Z→06:00Z deadline, P2 TG alert if
media-integrity/linkedin-token still dark, self-disables on all-green.
media-heal is demand_driven (stale stamp OK — no heals = no stamps).
