# Postgres torn-WAL root cause: stop_grace_period vs slow checkpoints (2026-12-11, PR #3552)

## Root cause (confirmed with live evidence)

social-postgres went through `invalid record length ... got 0` recovery TWICE
in 47 minutes on 2026-12-11 (16:04 + 16:51 UTC). The mechanism:

- Checkpoint **write phases measure 50-75s** on this host (slow fsbridge IO,
  even for only 3-5% of buffers).
- Docker's default stop timeout is **10s**.
- Every engine/host restart wave (WSL boots, Docker Desktop restarts, deploy
  waves — see mass-restart memory class) SIGKILLed postgres mid-checkpoint →
  torn zero-filled WAL tail. Recovery usually succeeds but truncates tail
  transactions and can escalate to unrecoverable corruption (the metabase
  volume class of 2026-12-10).

Durability settings were NEVER the problem: `fsync=on`, `full_page_writes=on`,
`synchronous_commit=on`, `wal_level=replica` all correct.

## Fix

PR #3552: `stop_grace_period: 150s` on both `social-postgres` and `postgres`
(metabase) in `deploy/socialauto-standalone/docker-compose.yml`. Fast shutdown
+ final checkpoint now has time to finish before SIGKILL.

NOTE: the compose change only takes effect on container RECREATE — a plain
restart keeps the old 10s timeout baked into the container config. After the
PR deploys, verify with:
`docker inspect -f '{{.Config.StopTimeout}}' social-postgres` — hmm, actually
stop_grace_period lands in HostConfig? Check `docker inspect social-postgres |
grep -i stop` — the container must be recreated, not just restarted.

## Adjacent findings fixed same day

- `pg_stat_tmp` was MISSING inside the v17 volume — PG17 writes
  `pgss_query_texts.stat` there per transaction and logged errors at ~200/s.
  Recovery startups do not recreate it. Fixed live: `docker exec -u postgres
  social-postgres mkdir -p /var/lib/postgresql/data/pg_stat_tmp` — errors
  stopped immediately. If the volume is ever rebuilt from a tarball, recreate
  this dir.
- NO automated pg_dump of social_automation existed anywhere. Now:
  `~/scripts/social_pg_backup.sh` daily at 03:23 UTC (cron), gzip-verified,
  7-day retention into `~/backups/`. First verified dump:
  `social-automation-pgdump-20261211T172339Z.sql.gz` (51MB).
- No duplicate-writer topology on social_postgres_data_v17 (verified: only
  social-postgres mounts it) — that was the metabase incident's cause, not
  this one's.
- Host memory pressure remains the upstream driver of restart waves: 11GB
  WSL VM, 437Mi free, 5.2GB swap used. Container mem governance exists but
  the VM itself is undersized for the estate.

## Verification signal after next restart wave

Clean shutdown lines in postgres logs (`database system is shut down`)
instead of `invalid record length` — that is the proof the fix works.

## Related

- `postgres-metabase-wal-corruption-2026-12-10` — the escalation class
- `meta-brain-architecture-2026-12-11` — the supervisor that detects the
  downstream blindness these restarts cause
