# dmr-endpoint-watch false UNHEALTHY — stale probe container name (fixed 2026-12-12)

## Symptom
`~/logs/dmr-endpoint-watch.log` reported `DMR endpoint UNHEALTHY ... result: unhealed`
at 22:00Z and 22:30Z while the DMR backend was actually fine.

## Root cause
`PROBE_CONTAINER = "social-worker-publishing"` in
`~/scripts/dmr-endpoint-watch.py` (home-ops repo) went stale: after the
~22:20Z Docker Desktop restart the publishing worker came back as
`a73269425e49_social-worker-publishing` (compose hash prefix). `docker exec`
failed → `probe_health()` false-negatived → two unhealed alarms + backup
scans that also probed via the same dead exec path.

## Fix (home-ops 6f51889, pushed to main)
Added `_probe_container()`: resolves a live container at probe time —
tries `social-worker-publishing`, `social-api`, `social-worker-default`,
then any running name containing `social-worker`. Manual run after patch:
`DMR endpoint healthy`. Same stale-name hazard exists in OTHER scripts
that hard-code `social-worker-publishing` (dmr_pressure.py,
newsletter_recover.py, post_merge_restart.py, wa_coexist_watch.py,
x_session_sync.py, ig_link_probe.py, slack_token_sync.py,
dmr_env_drift.py) — not yet patched; patch on next failure or sweep.

## Context — the 22:0x-22:3xZ noise window was the Docker Desktop restart
- dmr-tunnel-watch / dmr-ram-guard flaps, watcher-agent + service-agent
  `Connection refused/reset` to SOCIAL_API_URL :8083, docker-churn-ops
  buildx `unix:///var/run/docker.sock` errors, wa-* facebook.com HTTP 500s —
  ALL transient fallout of the engine restart ~22:20Z (containers show
  Up 6-14min). All self-recovered; 8083 health=200, :9229 CDP=200.
- cdp-debug-watch restarted debug chrome twice, last state recovered.

## Host RAM is the standing stressor
Windows: vmmemWSL ~10.6GB, com.docker.llama-server ~2.8GB (DMR), Devin ~1.7GB,
chrome ~1GB+. Host free dipped to ~1GB → dmr-ram-guard evicted 4 models at
00:10 local, warm-restored at 00:10:07, RAM file went stale once at 00:30
(host_gates_check writes ~/.local/state/host-gates-ops/host-ram-available-mb
on its own cadence; guard skips when >15min old — by design, no live spawn).
Guard is doing its job; no action needed unless evictions thrash.
