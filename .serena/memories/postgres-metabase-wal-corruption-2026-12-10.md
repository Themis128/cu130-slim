# metabase/Infisical Postgres WAL corruption + clean-volume rebuild (2026-12-10)

## What happened

The shared metabase/Infisical Postgres volume `cu130-slim_postgres_data`
suffered WAL checkpoint corruption (`invalid resource manager ID in checkpoint
record`, then `PANIC: could not locate a valid checkpoint record`). The first
corruption appeared after the Docker Desktop/backend restart wave documented in
`mass-restart-deploy-race-2026-12-10.md`.

Root cause was duplicate-runner topology: the standalone production `postgres`
service and the root-compose dev `postgres` service (`dev-postgres`) could both
mount the same project-local volume and both expose the network alias
`postgres` on `cu130-db`. A brief post-repair resurrection of the dev runner
re-corrupted the volume after the first `pg_resetwal`.

## Recovery that worked

1. Stopped both writers and preserved forensic copies:
   - `/home/tbaltzakis/backups/postgres-metabase-pre-pgresetwal-20261210T175135Z`
   - `/home/tbaltzakis/backups/postgres-metabase-post-concurrency-20261210T180913Z`
2. Took the known-good logical dump:
   `/home/tbaltzakis/backups/postgres-metabase-pre-pgresetwal-20261210T175135Z/pgdumpall-after-reset-20261210T175340Z.sql.gz`
3. Rebuilt into a clean volume `cu130-slim_postgres_data_v3` rather than
   trusting the twice-corrupted physical data directory.
4. Restore verification: databases `infisical`, `metabase`, `postgres`;
   metabase 205 public tables / 4 `core_user` rows; infisical 173 public
   tables / 611 `secrets_v2` rows. Restore stderr had only the two expected
   bootstrap collisions (`role metabase exists`, `database metabase exists`).
5. Post-restore backup:
   `/home/tbaltzakis/backups/postgres-metabase-v3-pgdumpall-20261210T182553Z.sql.gz`
   (gzip verified, mode 600).

## Runtime truth after recovery

- Production `postgres` mounts `cu130-slim_postgres_data_v3` and is healthy.
- `dev-postgres` remains stopped and still points at the old corrupt volume in
  its existing container config; do not start it. The compose fix isolates any
  future dev-profile recreate to `cu130-slim_postgres_data_dev`.
- `metabase` is healthy, login succeeds, `/api/database/1/healthcheck` is ok.
  Its SocialAuto datasource password had drifted and was updated through the
  Metabase API; schema sync then ran successfully.
- Infisical the application is intentionally retired (#3191/#3197); the
  `infisical` database is retained and verified intact, including identity
  `social-api`.
- Compose convergence must never point production back at
  `cu130-slim_postgres_data`; that volume is forensic-only unless manually
  inspected.

## n8n angle

n8n execution 7436 (`tiktok-video-post`) was a real n8n crash artifact:
`WorkflowCrashedError: Workflow did not finish, possible out-of-memory issue`,
last node `Every 2 Days`, 17:00:27Z. The workflow is active and its schedule
trigger is registered, but this is a recurring memory-sensitive class: 6151
also crashed on the Dec 6 schedule and 5802 errored in DMR caption generation
on Dec 4. Do not retry blindly if a run may have side effects; 7436 died before
the publish path. n8n itself is healthy on `social-postgres` and recent fleet
executions are otherwise successful.
