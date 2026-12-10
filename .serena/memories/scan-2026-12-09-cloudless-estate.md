# Scan findings 2026-12-09 (first grafana-MCP estate scan — writeback per C2 loop)

## cloudless.gr platforms health — ALL GREEN
- All http probes success=1; latencies: cloudless.gr 171ms, social.cloudless.gr 167ms,
  cloud.cloudless.gr 166ms, espocrm 328ms, n8n 298ms, appflowy 277ms, postiz 298ms
- slowest: docs-service cluster-internal 1.2s (investigate if user-facing)
- Zero pod restarts in 24h across ALL namespaces — no crash loops
- Zero CPU throttling anywhere

## THE structural bottleneck: k3s node memory at 80.8%
Top consumers MiB: prometheus 442, grafana 287, espocrm-mariadb 280, minio 227,
cloudless-app 203, loki 197, uptime-kuma 160
IRONIC HEAVYWEIGHT: the monitoring stack itself (prom+grafana+loki+tempo) eats ~1GB
of the small node. Architecture proposals:
1. loki-persist-ops lane already exists — move loki chunks to R2/S3 (frees memory pressure)
2. prometheus retention/scrape-interval tuning on the small node
3. verify cloudless-app replica count — 4 different replicaset pods observed
   (79784986bb/798fdfbddb/d459bf8f9/ddb9cb9f4) — if all live, that's scale-vs-need drift
4. espocrm is top CPU (101m) — small absolute, not a bottleneck

## Lane verification
grafana MCP path confirmed end-to-end: token auth → datasource discovery → promql
through /api/datasources/proxy/uid/... — the fleet is operational.
