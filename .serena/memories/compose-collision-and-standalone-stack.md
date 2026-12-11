# Compose collision + socialauto-standalone ownership (2026-11-27)

## Topology
TWO compose projects run on the office docker engine and BOTH define
overlapping services:
- cu130-slim (root docker-compose.yml): social-api, celery-beat,
  social-worker-{default,messenger,meta}, all infra services.
- socialauto-standalone (deploy/socialauto-standalone/docker-compose.yml,
  project name socialauto-standalone): the RESCUE stack — owns the
  production DATA layer (social-postgres, redis are BOTH standalone
  containers on cu130-db + socialauto-standalone_default networks),
  social-worker-{media,publishing}, n8n, n8n-task-runner,
  social-frontend, social-cloudflared (the tunnel!), comfyui-gpu,
  messenger/fb/tiktok sidecars, social-metrics.

## Collision mechanics
Root compose `up -d <svc>` tries to create its own redis/social-postgres
-> `Conflict. The container name is already in use` -> the service-level
recreate races leave hash-renamed orphans (e.g. f6390cf26c3c_social-worker-meta)
which KEEP RUNNING under restart=unless-stopped -> duplicate celery
workers consuming the same broker. Fix: `docker compose up -d --no-deps
<svc>` skips dep-creation; verify `docker inspect` project/service labels
before removing a container (hash-named != orphan — can be the live one).

## env_file trap
standalone compose has `env_file: .env required:false` resolving to
deploy/socialauto-standalone/.env — was MISSING -> recreated workers
crash-looped on default JWT_SECRET_KEY. Root .env was copied there
(gitignored). Also added MESSENGER_REDIS_URL to all 7 worker env blocks
(PR #2723) — without it every messenger-redis consumer NOAUTH-fails
(matrix_messenger x563/day class).

## Watcher false-negative fixes (PR #2722)
- ig_bl_session_drive --skip-drive now exits 0 healthy / 1 VERIFY_FAIL /
  3 inconclusive (api_python/docker/DB crash emits no VERIFY line).
- ig_bl_lane_watch._probe() is tri-state; inconclusive never marks dead,
  alerts only after 12 consecutive inconclusive runs.
- phone_fb_approve: empty device string -> transient 'no-device' retry
  instead of permanent not-allowlisted refuse (partial card render).

## ntfy bulk purge caution
ntfy_purge.py sleeps 1s/delete; ~1000 msgs takes >45min and sustained
deletes make ntfy 429 for EVERYTHING (including new alert publishes and
the digest itself — digest then falsely reports 0 msgs). Prefer
targeted purges per resolved class; if bulk needed, run in background
and expect the server to 429 meanwhile.

## 2026-11-27 pm — D1 PK repair table-loss incident (PR #2726)

**Symptom:** `D1 table 'posts'/'post_targets' still has no PRIMARY KEY — refusing to upsert` recurring in social-worker-publishing — all D1 upserts for those tables dead for hours.

**Root cause:** `db_sync._repair_d1_pk` did `DROP TABLE <t>` THEN `ALTER TABLE <t>_repaired RENAME TO <t>` — a failure between them left NO table. That's what happened: `_repaired` orphans existed, originals gone. Also note the repair's silent `return False` path (`if not info`) emits no "repair failed" log — absence of that log line means missing table, not a repair exception.

**Recovery recipe:**
```
docker exec social-worker-publishing python -c "
import asyncio; from app.services import db_sync
async def m():
    await db_sync.d1_client.execute('ALTER TABLE posts_repaired RENAME TO posts')
    # verify PRAGMA table_info(posts) → pk cols
asyncio.run(m())"
```
Then `docker restart` the worker — `_d1_pk_cache` caches False per-process so post-restore syncs refuse until restart. Verified: `Synced posts: 27 rows to D1 (0 errors)`.

**Fix landed (PR #2726):** swap now renames original→`_pre_repair`, promotes `_repaired`→original, drops aside last; missing-table path finishes whichever half-swap it finds. Unit test updated for the new SQL order + recovery coverage.

## ntfy_purge gotcha — fetch silently truncates under 429 (2026-11-27)

`fetch()` streams NDJSON via `poll=1&since=Nh`; when the ntfy server is
rate-limiting, the stream can break/return partial results and the
`except` in `main()` only prints `fetch {topic}: {e}` to stderr — the
run continues with whatever it got. Result: a "successful" purge that
missed ~half the matching messages (739 deleted, 710 more found on
re-run). **Always re-run the digest after a big purge** — if issues
count is still high, re-run the purge; also check stderr for fetch
warnings. Also: digest `--open-only` clusters merge by signature — a
surviving old message keeps first_seen/last_seen at ORIGINAL times,
so "stale-looking" clusters can be live survivors, not re-posts.
