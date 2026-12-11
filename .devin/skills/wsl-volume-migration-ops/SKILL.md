# WSL Volume Migration Ops

Migrate docker container state out of a WSL distro's filesystem into named
volumes so the distro can be unregistered — the canonical cutover runbook,
built live during the Ubuntu-24.04 removal (2026-12-11/12). Companion to
`wsl-distro-migrate` (the reverse direction: Windows→distro moves) and
`wsl-fsbridge-ops` (the 9p disease that dictates which lanes are safe).

## Core architectural fact

**Named volumes live in the `docker-desktop` backend distro, not the user
distro** — they survive `wsl --unregister` of Ubuntu-24.04 untouched, and they
never traverse the fsbridge/9p layer at runtime. They are the correct target
for ALL heavy or stateful container data. NTFS paths are correct for small
config text (compose files, .env) — nothing else.

## The copy-lane truth table (all verified live, some the hard way)

| Lane | Verdict | Notes |
|---|---|---|
| Helper container in-VM copy (`docker run -v /src -v vol:/dst alpine cp -a`) | **THE lane** | ~500MB/s+ on NVMe — 22.4GB copied in ~45s. Reliable because both ends are in-VM |
| `wsl.exe tar cf - . \| tar -xf -` through **cmd.exe** pipe | Works for small/medium trees | byte-stream pipe; 80MB config tree fine |
| Same pipe through **PowerShell** | **BROKEN — never use** | PS pipes objects not bytes; binary mangled silently (items=0 at destination) |
| Files written INTO `\\wsl.localhost` or `/mnt/c` paths **by docker containers** | **PHANTOM — never use** | 9p-proxy writes don't materialize on real NTFS; a whole 23GB "copy" validated as present in-container but the destination dir didn't even exist in Windows |
| drvfs writes (`cp` to `/mnt/c` from WSL) | Flaky | partially materializes (5 entries in WSL view vs 1 in Windows) — verify or avoid |
| Small text files via `wsl.exe cat x > win-path` in cmd.exe | Works | byte-stream; the .env lane (never print content — secrets) |

## The symlink trap

Compose deployments that bind `./storage-models` may actually be symlinks
(`storage-models -> /home/tbaltzakis/cu130-slim/storage-models`). Bind-mounting
the symlinked tree into a helper container does NOT traverse into the real
tree — inside the container the target simply doesn't exist
(`can't stat '/src/storage-models/models/.': No such file or directory`).
**Always mount the REAL resolved paths** (`/home/tbaltzakis/cu130-slim` as a
second mount) when copying. `cp` errors hidden behind `2>/dev/null` made the
first pass silently copy nothing — never suppress copy errors in migration
code without a post-verify count.

## Cutover sequence (what worked)

1. Inventory binds: inspect every container for `/home/tbaltzakis` or
   `\\wsl.localhost` sources (`scripts/bind_inventory.py` — rows of
   name|state|type|source|target).
2. Identify the compose project(s) — labels, not guesses:
   `docker inspect <c> --format '{{index .Config.Labels "com.docker.compose.project"}}'`.
   Production here is `socialauto-standalone` with working dir
   `<deploy>/deploy/socialauto-standalone` — service names in the yaml differ
   from container guesses (`social-media-comfyui-gpu`, not `comfyui`).
3. Create volumes, run the in-VM copy (one helper container, all mounts).
4. Verify volume content sizes BEFORE proceeding (`docker run --rm -v vol:/m alpine du -sh /m`).
5. Copy the config tree to NTFS via cmd-pipe tar EXCLUDING data dirs
   (symlinked or not — they're in volumes now). Copy every `.env` in the
   symlink chain as REAL files — tar archives symlinks as symlinks, which
   Windows extraction drops: check both the deploy-root `.env` and the
   project-level `deploy/socialauto-standalone/.env` (compose auto-loads
   `<projectdir>/.env` for interpolation — missing file = blank passwords).
6. Write the migration override yaml: volume entries keyed by container
   target path REPLACE base-file binds for the same target in compose merge.
   Declare each volume `external: true` in the override.
7. Validate gates BEFORE any recreate — `scripts/cutover_exec.sh` pattern:
   env files present+ sized, unset-var warnings < 10, zero blank critical
   passwords in `docker compose config` output, volume refs present.
   Abort beats a broken recreate at 2 AM.
8. `docker compose -f docker-compose.yml -f docker-compose.volume-migration.yml up -d`
   from the Windows tree — only config-divergent containers recreate.
9. Verify: container health census, API probe, publishing worker firing.
   THEN the unregister phase (separate runbook step — cron/runners/serena
   re-point first).

## Scripts

- `scripts/bind_inventory.py` — full fleet bind-mount inventory filtered to distro paths
- `scripts/copyjob.sh` — the in-VM copy job (runs inside the helper container)
- `scripts/cutover_exec.sh` — gated execution: validation gates → recreate → health probes, logs to a file, safe against connection drops
