# k8s-infra-ops

Two stdio JSON-RPC MCP servers for the SocialAuto infra surface:

- `scripts/kubernetes-mcp-server.py` — kubectl wrapper (k8s_get/apply/delete/logs/exec/scale/context/rollout/events/top/run_job) against the OMV k3s cluster.
- `scripts/infra-mcp-server.py` — host/docker health (infra_health/containers/probe/logs/cron_log/restart/tailnet/disk).

Registered in `.devin/mcp_config.json` as `kubernetes` and `infra`.
If `mcp_call_tool` doesn't see them, the client hasn't reloaded the config —
drive them over stdio directly:

```bash
cd .devin/skills/k8s-infra-ops/scripts
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"infra_health","arguments":{}}}' \
  | python3 infra-mcp-server.py
```

## k8s layout

- Cluster: OMV k3s on Pi (arm64, node `omv` 192.168.1.128), always-on.
- Namespace `socialauto-ops` carries `CronJob li-scout-heal` (*/30) — the
  LinkedIn scout-sidecar session watcher (HTTP-only, no docker).
- Sidecar reachable from cluster at `192.168.1.23:9225` (LAN dual-bind in
  `deploy/socialauto-standalone/docker-compose.yml`); bridge at :9223.
