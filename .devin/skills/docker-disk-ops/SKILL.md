---
name: docker-disk-ops
description: Docker disk governance on the OFFICE host — the safe orphan-volume prune lane (hex-anonymous + dead buildx ONLY, never named session/data volumes) and the browser-session volume backup lane to Cloudflare R2. Use when docker disk usage grows, C: pressure builds, before any volume cleanup, or to protect login sessions. Complements WSL-Sparse-Nightly (which reclaims vhdx slack AFTER prune).
---

# docker-disk-ops

Owner directives served: C: under 70%, no data loss ever, zero cost, Cloudflare-first.

## The 2026-12-09 truths (why this skill exists)

1. Orphaned-volume accumulation is the vhdx growth engine: recreate waves leak
   anonymous volumes — 176 volumes/41GB measured, 26GB orphaned in one night.
2. `docker volume prune` blind is DANGEROUS here: orphaned session volumes carry
   live logins (`linkedin_browser_data` enabled the sidecar resurrection while
   technically orphaned), `docker-model-runner-models` is DMR's store though
   invisible to container mount audits.
3. Prune must run BEFORE sparse — sparse compacts slack, it doesn't create it.

## Lanes

- `scripts/safe_volume_prune.sh` — deletes ONLY hex-anonymous + dead buildx
  `_state` orphans. Protected-name guard list inside. Idempotent, logs to
  /tmp/safe-volume-prune.log. Run nightly BEFORE WSL-Sparse-Nightly (chain them
  in the scheduled task: prune → sparse).
- `scripts/session_volume_backup.sh` — tars `*_browser_data`/`_profile` volumes
  via ephemeral alpine (already on host — no new container) for R2 upload.
  A lost session volume = a dead login = a human 2FA gate; backups are cheap.

## Manual verify after any prune wave

```
docker system df   # volumes count + reclaimable should stay small
```
