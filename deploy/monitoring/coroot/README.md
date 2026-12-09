# Coroot — eBPF APM for the k3s estate

Coroot is the architecture-analysis layer: zero-instrumentation (eBPF) service
maps, anomaly detection and bottleneck identification across every pod/node.
Chosen because serena-verified the codebase carries rich Prometheus metrics
but ZERO OTEL/tracing instrumentation — eBPF needs none.

## Deploy (on the omv host or any kubectl lane)

```bash
helm repo add coroot https://coroot.github.io/helm-charts
helm repo update
kubectl create namespace coroot 2>/dev/null || true
helm install coroot coroot/coroot -n coroot \
  --set prometheus.enabled=true \
  --set agent.enabled=true
# expose on the tailnet only:
kubectl -n coroot patch svc coroot-coroot -p '{"spec":{"type":"NodePort","ports":[{"port":8080,"nodePort":30099}]}}'
```

Then reach it at `http://<omv-tailnet>:30099` and wire the MCP:
`jamesbrink/mcp-coroot` (or the Meritocra community server) with
`COROOT_URL=http://<omv-tailnet>:30099`.

Coroot ships its own embedded Prometheus — point it at the existing k3s
Prometheus instead when the scrape federation is ready.
