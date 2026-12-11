# li-scout-heal lane moved off dead :9225 (2026-12-11 night)

## What broke
- k8s CronJob `li-scout-heal` (ns socialauto-ops) targeted `http://192.168.1.23:9225` — the LAN publish only the RETIRED standalone sidecar ever had. Post-#3525 the canonical `dev-linkedin-browser-sidecar` has NO host port, so every heal run timed out.
- Host `localhost:9225` was answering with the STANDALONE container (rate_limited redirect_loop, dead session) because it resurrected after the Docker Desktop engine restart — created from the stale non-git worktree `C:\Users\tbaltzakis\.worktrees\pr-1719\deploy\socialauto-standalone\docker-compose.yml`, which defined the service UNGATED.

## Fixes landed
- `docker stop linkedin-browser-sidecar` + restart=no. Stays Exited.
- Worktree compose patched: `profiles: ["browser-sidecars"]` added (+ .bak-20261211) so stray compose-ups cannot resurrect it.
- k8s CronJob `li-scout-heal` SUSPENDED. NOTE: `ops-ledger-watch.py` auto-resumed it — patched (home-ops `812090e`) so suspended is now the expected/ok state.
- New host lane: `~/scripts/li-scout-heal-docker.sh` (home-ops `85c8827`) — runs li_scout_session_heal.py via `docker run --network cu130-backend` with LI_SIDECAR_URL=http://linkedin-browser-sidecar:9225, LI_BRIDGE_URL=http://engagement-browser:9223, creds+TG/ntfy env passthrough, state bind-mounted to ~/.local/state/li-scout-heal. Cron `4,34 * * * *` flock-guarded. Verified probe → logged_in:true.
- `li-heal-escalate.py::_probe` uses the docker wrapper (240s) instead of dead localhost:9225.
- sidecar-relogin skip default already landed (home-ops `0cb5572`).

## Verified
- dev-linkedin-browser-sidecar Up healthy, /session → logged_in:true on /feed/.
- docker_engine_guard all ok; phone ADB + microsocks :18080 live.

## Gotchas
- k8s→host works for 0.0.0.0-published ports (:9223, :6080 verified) — :9225 was simply never published by the canonical sidecar.
- ops-ledger-watch check_k8s now returns ok when the CronJob is suspended.