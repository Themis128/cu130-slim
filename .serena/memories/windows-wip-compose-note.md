# cu130-slim — Windows checkout WIP note (2026-12-04)

The BACKLOG note about flipping `env_file required: false → true` in `C:\Users\tbaltzakis\cu130-slim` is **stale**: the Windows checkout's docker-compose.yml (at a3ff122 + WIP) has NO `env_file required:` blocks at all — it relies on `${VAR:?}` required-var interpolation instead (see comment near line 2642). Master (post-#3026) uses `required: true` env_file entries in the WSL copy.

When the Windows WIP lands: do NOT re-add `required: false` entries — if the merge with master pulls in `required: true` env_file blocks, keep them. Verify `.env` files exist for every env_file entry before the next `docker compose up`, since `required: true` hard-fails on missing files.

The Windows checkout is also well behind master with extensive uncommitted WIP (social-worker-reports service, Kakkava mount, many skill edits) — owned by another agent session; do not clobber.

## cloudless.gr cross-repo lessons (from the cloudless.gr serena project memory `cloudless-ops-critical-lessons`)
- Linux `~/cloudless.gr` working tree is shared by parallel sessions — commit early, checkouts happen under you.
- D1 `D1_DISCRETIONARY_WRITES` flipped to `"1"` 2026-12-04 — analytics_events now lands rows at 5% deterministic sampling.
