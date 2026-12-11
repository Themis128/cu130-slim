# Nextcloud Notes category casing — incident + rules (2026-12-04)

## What happened
`backend/scripts/sidecar_landscape_audit.py` had `NOTE_CATEGORY = "Ops"` while `slack_ops_journal.py` uses `_NOTE_CATEGORY = "ops"`. The Nextcloud Notes API materializes the `category` field as a folder name VERBATIM → server ended up with both `Notes/Ops` and `Notes/ops`, a case-only duplicate. The Windows desktop client (case-insensitive) failed every sync run with "local file or folder name clash" (~2k error lines). Same latent pattern was found+fixed in `Notes/SocialAuto/Ops` (category `SocialAuto/Ops` → renamed to `SocialAuto/ops`).

## Rules
- Nextcloud Notes `category` values must be lowercase-canonical: `ops` (never `Ops`); `Company Brain` is a separate legit category.
- Nested categories like `SocialAuto/ops` map to `Notes/SocialAuto/ops/` — the casing rule applies to every path segment.
- Before adding a NEW Notes-writing job, reuse an existing `NOTE_CATEGORY` constant or match the lowercase convention.

## Repo + deploy state
- Committed: WSL cu130-slim checkout, commit `8bc71c9ed` on master.
- Applied uncommitted: `C:\Users\tbaltzakis\cu130-slim` working tree (stale/dirty clone — do NOT commit there).
- Workers do NOT bind-mount backend/ — baked image; commit lands on next rebuild.
- **INTERIM hot-patch**: `social-worker-default` patched live via `docker exec sed` (verified `NOTE_CATEGORY = "ops"` at :31) — ephemeral, dies on container recreate. The audit task runs daily 09:50 (`sidecar-landscape-audit` beat). If `Notes/Ops` reappears: recreate wiped the hot-patch or another writer exists — re-run the clash audit SQL.

## Server-side repair recipe (verified)
- `occ files:move -f <src> <dst>` / `files:delete -f` work on `files/`, `files_versions/`, `files_trashbin/` paths.
- Deleting a trashed folder drags its associated VERSIONS into `files_trashbin/versions/` — rescue them into `files_versions/<dir>/` first, then delete empty shells.
- Audit: `psql oc_filecache` GROUP BY `parent, lower(name)` — parent=-1 rows are per-storage roots, ignore. Trash-dir names carry `.d<ts>` suffixes — use `%Ops%`-style broad patterns, not `/Ops/`.