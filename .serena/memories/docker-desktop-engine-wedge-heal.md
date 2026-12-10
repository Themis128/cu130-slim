# Docker Desktop full-engine wedge — heal (verified 2026-12-10)

Signature: BOTH access surfaces dead at once — WSL `docker ps` fails on
/var/run/docker.sock (dd-user-distro-proxy crash-loops, exits status=1)
AND Windows npipe `dockerDesktopLinuxEngine` missing. `wsl.exe -l -v`
shows docker-desktop distro Running but the engine inside it is wedged;
`docker.exe desktop status` hangs.

Heal (worked 2026-12-10, engine up in ~10s, all containers+ports healed):
```
powershell -NoProfile -Command "Stop-Process -Name 'Docker Desktop' -Force; Stop-Process -Name 'com.docker.backend' -Force; Start-Sleep 3; Start-Process 'C:\Users\tbaltzakis\AppData\Local\Programs\DockerDesktop\Docker Desktop.exe'"
```
Per-user install path (AppData\Local\Programs\DockerDesktop), not Program Files.
After: playwright MCP (mcp-docker github profile) lists tools again.

Do NOT `wsl --shutdown` for this class — it kills the agent's own distro.
The npipe-wedge-only class (WSL docker.sock alive) is different — see
AGENTS.md 'dockersock-bridge fallback'.

Used for: Motor Oil SF portal login (motoroilhe, career2) — password
reset via Gmail link, creds stored %APPDATA%/devin/secrets/successfactors.json.