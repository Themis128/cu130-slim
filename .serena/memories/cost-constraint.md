# COST CONSTRAINT (owner directive 2026-12-09 — high priority)

The owner does NOT want to pay money. Every architecture/infra decision must:
1. Prefer free tier / self-hosted / zero-cost options — always
2. FLAG any pick that incurs cost before executing it
3. Cloudflare R2 free tier (10GB storage, free egress class) is IN BOUNDS —
   paid plans are not. CF Workers free tier in bounds.
4. When tuning existing infra, prefer deletion/consolidation over expansion.
   Examples in force: vestigial cloudflare-tunnel k3s deployment cleanup,
   prometheus retention tuning (smaller footprint = free), ollama retirement.
