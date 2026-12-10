# GitHub-first tool/skill discovery (owner directive 2026-12-09)

When a capability is needed, serena must RESEARCH GITHUB for existing tools,
skills, and proven patterns BEFORE building — adopt or adapt battle-tested
work instead of greenfield code. Rules of engagement:
- evaluate fit against owner constraints: zero-cost, no-new-containers,
  Cloudflare-first, posting-via-SocialAuto
- prefer PATTERNS over standing infrastructure: adapt the mechanism into the
  existing estate rather than adopting new containers/services
  (2026-12-09 example: offen/docker-volume-backup 4.1k★ pattern adapted as a
  scheduled lane with the already-present alpine image — not its container)
- verify star-count/maintenance before trusting; record what was adopted and
  what was deliberately rejected in serena memory so future scans don't
  re-research the same ground
