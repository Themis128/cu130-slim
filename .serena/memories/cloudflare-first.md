# CLOUDFLARE-FIRST (owner directive 2026-12-09 — high priority)

The cloud provider is Cloudflare. Advantage ALL its free solutions wherever implementable:
- R2 free tier (10GB) — object storage (loki chunks migration in flight uses this)
- Workers free tier + Workers AI — serverless compute + AI inference (already primary NLP fallback)
- Cloudflare Tunnel — zero-cost ingress (already serves *.cloudless.gr)
- Pages, D1 free tier, CDN/Cache, Email Routing
RULE: when an architecture need appears, check the Cloudflare free-tier fit FIRST
before any other provider, new self-hosted service, or paid anything.
Combined with the cost rule: owner does not want to pay money — CF free tier is the cloud budget.
