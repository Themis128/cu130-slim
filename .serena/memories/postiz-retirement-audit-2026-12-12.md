# postiz retirement fallout audit — 2026-12-12

Delegated read-only audit outcome: the loose end from
`estate-pr-sweep-2026-12-11` is stale. `exchange-linkedin-oauth-code.yml` in
Themis128/cloudless.gr was repaired by PR #2620 (merged 2026-12-11T22:24Z):
`LINKEDIN_REDIRECT_URI` now defaults to `http://127.0.0.1:8765/callback`, and
the remaining postiz reference is only a historical comment.

postiz.cloudless.gr is verified fully dead: no DNS record, absent from all
four tunnel ingress lists, curl cannot connect. Remaining references in both
repos are dead config/docs/comments. Exception: cu130-slim `docs/CODEMAP.md`
`/admin/postiz` is a live SocialAuto feature reusing the name and must not be
purged.

n8n-sandbox Access app fc344551 is not orphaned in effect: the public
hostname still routes through the healthy social-cloudless tunnel to
`n8n-sandbox:8081`, and HTTPS probes redirect into Cloudflare Access. Deleting
the Access app would expose a live internal service. The only residual owner
question is whether the public hostname should exist at all; no mutation was
approved or performed.

Lane feedback: cloudflare/cloudflare-api and n8n MCP connections failed in
that delegated session, so the auditor used the Cloudflare REST token lane
successfully. Treat single connect failures as the documented startup race
before declaring the MCP route dead.
