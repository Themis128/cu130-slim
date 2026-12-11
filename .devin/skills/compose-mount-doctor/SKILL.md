---
name: compose-mount-doctor
description: >
  Fleet-wide scan for broken compose bind-mounts (MISSING / EMPTY sources)
  and bogus healthchecks (NOBIN tool absent, DEADPORT wrong port) across all
  running containers on the OFFICE Docker Desktop engine. This is the bug
  class that made social-media-comfyui-gpu unhealthy for weeks. Use after
  checkout moves, WSL bounces, recreates, or unexplained unhealthy containers.
---

# compose-mount-doctor

Tool: `scripts/mount-doctor.sh` — run in WSL where docker socket lives.

## The 2026-12-11 truths (two real instances found)

1. **EMPTY mount source**: `social-media-comfyui-gpu` mounted
   `cu130-slim-deploy/storage-models` — empty because the deploy tree is a
   thin checkout; the 23 GB of models live in `cu130-slim`. Fixed with a
   symlink; container needs restart to heal. Any deploy-tree path that is a
   submodule/sparse dir is a candidate.
2. **Bogus healthcheck**: same service checked `wget -qO- ... :8188` — wget is
   NOT in the image AND ComfyUI serves :8000. The container was healthy the
   whole time; autoheal would have restart-looped a working service. Fix
   landed upstream: `curl -fs ... :8000`.
3. **fsbridge poison**: `social-metrics` crash-looped (`nginx: no events
   section`) because its bind-mount VIEW was poisoned after a WSL bounce —
   the file on disk was fine. Restart does NOT heal this class; `docker
   compose up -d --force-recreate` does (see wsl-fsbridge-ops).

## What it reports

- `MISSING` — bind source path does not exist on host (worst).
- `EMPTY` — bind source exists but is empty (comfyui class; sometimes legit —
  runtime-populated dirs — reported as WARN, check `Mounts` destinations).
- `NOBIN` — CMD-SHELL healthcheck tool absent from image (`wget`, `curl`,
  `node`, ...). Only audits shell-form checks — CMD-array form (portainer's
  `/busybox/wget`) needs no shell, correctly skipped.
- `DEADPORT` — healthcheck probes a port the container isn't listening on
  (checked against `ss -tln` inside the container when exec'able).
- `INCONCLUSIVE` — container mid-restart / not exec'able; rerun to confirm.

## False-positive guards (learned 2026-12-11)

- Skip `/var/lib/docker`, `/var/*` engine-side paths — they resolve inside the
  docker-desktop VM, not the distro fs; checking them on the distro is wrong.
- A container mid-restart can't exec — flag INCONCLUSIVE, not NOBIN.
- EMPTY runtime dirs (pid dirs, socket dirs, freshly-created upload dirs) are
  WARN not ERROR.

## Related

- `wsl-fsbridge-ops` — the poisoned-mount class (EMPTY inside container while
  host file is fine), heal = recreate or full wsl shutdown.
- `stack-doctor` — bind-mount drift on the OLD Windows-side mounts (C:\\ path).
- `docker-disk-ops` — volume-side debris.
