# Estate PR sweep + cloudless.gr tunnel cleanup (2026-12-11/12)

## cloudless.gr (Themis128/cloudless.gr)
- PR #2618 merged: Tailscale fabric drift fixes (deleted dead n8n-tailscale Ingress -> svc:n8n GC'd, 9 VIPs approved; box1 device deleted; live ACL codified into infrastructure/tailscale/acl-policy.example.json; office-1 Serve cleaned; scripts tailscale-admin-api.py + tailscale-approve-service-hosts.py fixed).
- PR #2619 merged: n8n.cloudless.gr repointed to office-1 Docker n8n via social-cloudless tunnel (Access app kept); postiz.cloudless.gr fully retired (tunnel ingress, DNS CNAME, Access app, k8s Probes, blackbox monitor). Hostname now 530.
- Grokbot ACL: kept as codified `acls` exception; CGNAT IPs may rotate -> tag-based grants migration is the documented future path.

## cu130-slim (Themis128/cu130-slim, production branch = master)
- Working tree had 134 uncommitted files (66 M + 68 ??) of accumulated skill work -> committed as chore/skills-sync-20261211, PR #3585, rebased onto master (6 add/add conflicts resolved taking master's newer versions: BACKLOG.md, meta-brain-ops files, threads_pwa_engage_pass.sh, linkedin-engagement-strategy-state.md), merged 2026-12-11T22:05:56Z.
- PR #3583 (serena ledger writeback GBP/passkey) merged earlier same evening.
- Local master synced; feature branches deleted.

## Loose ends
- postiz.cloudless.gr still referenced by exchange-linkedin-oauth-code.yml redirect URI, skills/postiz*, infrastructure/postiz/**, n8n workflow JSONs -> LinkedIn OAuth redirect will break; decide purge vs rebuild.
- n8n-sandbox Access app (fc344551) orphan candidate.
- D:\tailnet-watch has unrelated uncommitted changes (left untouched).
- docs/DISCREPANCIES.md notes repo ingress-rules.yaml is a stale snapshot vs live /etc/cloudless on omv.