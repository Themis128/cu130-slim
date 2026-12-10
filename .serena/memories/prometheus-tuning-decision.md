# Prometheus tuning decision (serena analysis 2026-12-09)

Verified live: kube-prom prometheus already runs retention=3d + retentionSize=2GB
— already tight for the small omv node. The 443MiB memory footprint is head-series/
in-memory index cost inherent to target count, not retention bloat.

DECISION: no retention change — it is already optimal. The remaining lever
(scrape interval 30s→60s, ~40-50% memory reduction) is deferred: real tradeoff
against alert granularity, and the node pressure that motivated it (81%) is
already solved at 63% after the loki orphan-deployment cleanup. Revisit only if
node memory exceeds 75% sustained.
