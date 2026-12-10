# Subdomain automation mandate (owner directive 2026-12-09)

Serena must CREATE ALL NEEDED AUTOMATIONS based on the owner's infra across ALL
cloudless.gr subdomains. Method:
1. Inventory every live subdomain + backing service (scan lanes: grafana MCP probes,
   cloudflared tunnel routes on omv, k3s services, docker estate ports)
2. For each: identify what automation is missing (health watch, self-heal, backup,
   sync, alerting) and create it — per the always-create-skills/tools rule
3. All automations register in the ops control plane (ops_watchers registry) so they
   are observable/toggleable, and route alerts through the telegram severity lanes
4. Zero-cost rule applies: prefer existing infra (celery watchers, host cron, n8n)
   before any new component; no new docker containers without owner approval
