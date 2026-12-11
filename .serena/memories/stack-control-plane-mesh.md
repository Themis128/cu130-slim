# Stack control-plane mesh — who manages the fleet (verified 2026-12-11)

No single meta-brain. Deterministic mesh — right design for a 12GB VM (no single point of failure, no LLM can hallucinate a destructive op).

## The brains (all resident containers unless noted)
- **stack-ops** — resource governor. Idle-sleeper (idle_min + CPU<3% x2 polls + CONN_STREAK=4 for open proxied conns) + transparent TCP wake-proxy on 21 listeners (:9223-9230, :8000, :1080, :8010, :8081, :3000, :8888, :5555, :9000, :8080, :9227/9228, :6080/6081/5900, :8199→comfyui). Control API :8787: GET /healthz /status /status/<n>; POST /wake/<n> /sleep/<n> /keepawake/<n>?ttl=. Config: stack-ops/services.json (bind-mounted, falls back to services.default.json on fsbridge poison). `docker stop` used → restart:unless-stopped keeps slept down.
- **compose-healer** — converger: starts `created` (never-started) containers + mail-probe. Only converges CREATED, never Exited → does NOT fight stack-ops sleeps.
- **autoheal** — restarts `unhealthy` every 120s (ONLY_MONITOR_RUNNING=false).
- **stack-watchers** — lane watcher incl. CDP lane probe (:9229/:9222). Logs `CDP not bound` when no debug chrome up — expected noise, not an error.
- **dmr-watchdog** — health-checks host.docker.internal:12435/engines/v1/models; transient `failed (1/3)` self-recovers (flaky single probe, not DMR down).
- **Windows layer** — Nightly-Vhdx-Compact 05:00 (self-contained: fstrim both distros → graceful DD quit → quiesce ALL wsl-exec probe tasks → wsl --shutdown → set-sparse + Optimize-VHD/diskpart → DD restart; once/day stamp + Global\vhdx-compact mutex), WSL-Memory-Watchdog, DevOptimizer-DiskSpaceGuard.

## Anti-fight rules (why the mesh doesn't self-conflict)
- stack-ops sleeps → stay slept (healer skips Exited, autoheal skips non-unhealthy).
- `docker stop` on an ops-managed container gets revived → durable retire = `docker rm` (ollama lesson).
- Exited containers: check `docker logs stack-ops | grep slept` BEFORE treating as casualty.

## Fleet-brain — BUILT 2026-12-11 (PR #3544)
- app/worker/tasks/fleet_brain.py — celery beat 'fleet-brain-orchestrate' */15. (Named fleet_brain — meta_brain.py is the #3545 funnel-supervisor worker.)
- Reads stack-ops /status + Redis journal (mb:journal / mb:last_action / mb:status keys), calls DMR chat (FLEET_BRAIN_MODEL override, qwen3 default, CF fallback), applies only through _sanitize: whitelist services + wake/sleep/keepawake verbs, FLEET_BRAIN_COOLDOWN_S per-service, keepawake TTL floor 60s, FLEET_BRAIN_MAX_ACTIONS budget.
- FLEET_BRAIN_MODE: off | advise (default — journals + TG intel advisory, mutates nothing) | act. Deterministic mesh stays authoritative; LLM proposals never trusted.
- FLEET_BRAIN_MODE: off | advise (default — journals + TG intel advisory, mutates nothing) | act. Deterministic mesh stays authoritative; LLM proposals never trusted.
- Env: FLEET_BRAIN_* + STACK_OPS_URL in app/core/config.py; roster entry in scripts/workforce_audit.py (autonomy=review).
- Do NOT build a second policy container — a duplicate `stack-brain` compose service was built + removed same-day; extend #3544's sanitizer instead.
- PREREQ FIXED 2026-12-11: DMR llama.cpp backend was stuck `Error` — `com.docker.nv-gpu-info.exe` missing from `~/.docker/bin/inference/` (copy from `DockerDesktop/resources/model-runner/bin`, then `docker model reinstall-runner`). Symptom: `/models` 200 but every `/chat/completions` 404 — meta_brain/n8n/all DMR consumers dead-on-arrival. Now `llama.cpp v1.0.0-cuda` Running. NOTE: reinstall-runner pulls `docker/model-runner:latest-cuda` and can wedge/bounce the DD engine (docker-desktop distro Stopped, fleet down ~15min) — plan it as maintenance; `wsl --shutdown` is policy-blocked, use `schtasks /run /tn WslRestartRecover` + DD restart.