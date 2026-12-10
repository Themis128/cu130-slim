# MCP fleet orchestration (owner directives 2026-12-09)

SERENA IS THE COMMAND HUB — closed-loop C2 for the whole MCP fleet:
1. ORDERS flow OUT: agents read this memory + lane orders from serena BEFORE acting
2. EXECUTION through the specialist MCP lane per the routing table
3. FINDINGS flow BACK: write outcomes into serena memories so the next lane inherits them
All code navigation/analysis passes through serena (never grep-first for code).

## Lane routing table

| Need | MCP/lane | Notes |
|---|---|---|
| Code symbols, refs, edits | serena native tools (this server) | find_symbol / find_referencing_symbols / replace_symbol_body; text search NOT in serena v2 — grep for plain text/config |
| Infra metrics + bottleneck analysis | grafana MCP (grafana/mcp-grafana) | k3s kube-prom-grafana tailnet http://100.74.191.58:30850; creds in org secrets GRAFANA_URL/GRAFANA_SERVICE_ACCOUNT_TOKEN (minted+verified 2026-12-09); admin user is tbaltzakis@cloudless.gr NOT 'admin'; rich metrics in app/services/metrics.py |
| Live infra vuln scanning | trivy MCP | extends CI trivy to the running estate |
| k3s cluster state/issues | kubernetes MCP + coroot (eBPF) | zero OTEL in code — eBPF correct gap-filler; deploy: deploy/monitoring/coroot/README.md |
| Docker estate inventory | docker MCP toolkit / socialauto MCP | NO new containers unless owner explicitly approves |
| Platform ops (posts/accounts) | socialauto MCP | posting rule: everything through SocialAuto pipelines |

## Verified estate facts (serena analysis 2026-12-09)
- metrics.py: full Prometheus instrumentation (25+ families) — grafana-mcp has deep data
- OTEL symbols: ZERO — tracing MCPs useless until instrumentation lands
- serena project config versioned at .serena/project.yml (python+typescript LS, LF, tools interface)
- serena MCP registered in .devin/mcp_config.json + .cursor/mcp.json (self-locating launcher, nvm-node probe)
