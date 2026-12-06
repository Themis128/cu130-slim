---
name: omv-docker-ports-ops
description: Diagnose and repair published Docker ports on the OMV host that time out externally while working locally — the stale iptables DOCKER-chain ACCEPT rule failure after daemon flaps/container recreates. Covers cloudflared tunnel routes (cloud/office/signal/push/matlab-api.cloudless.gr), the audit script, and the restart-based heal. Use when a *.cloudless.gr tunnel hostname times out but the container is Up.
---

# OMV docker published-port ops

OMV host: `ssh -i ~/.ssh/omv_id_rsa tbaltzakis@100.74.191.58` (github-omv tailnet; NOPASSWD sudo). Docker publishes ports via `docker-proxy` + two iptables layers:

1. **nat `DOCKER` chain** — DNAT `host_port → container_ip:port`
2. **filter `DOCKER` chain** — per-port `ACCEPT` rules for each published port (programmed at container start)

## Failure mode (hit 2026-11-30, ~1h outage)

After a Docker daemon flap, containers recreated and got **new IPs**. The nat DNAT rules updated correctly, but the **filter ACCEPT rules stayed pinned to old IPs** (or were never re-added). Symptom signature:

- `docker ps` shows container Up, port published on `0.0.0.0`
- `curl localhost:<port>` on the host → **200** (docker-proxy path works)
- External/tunnel request → **timeout** (packet DNATs to container IP, then hits `DROP all` in filter `DOCKER` chain)
- `cloudflared` logs: `failed to serve incoming request ... context canceled` per ingress rule

Verified split on 2026-11-30: `nextcloud:11000` + `collabora:9980` worked; `talk-hpb:8090`, `notify-push:7867`, `matlab-python-api:8010` were dead — their ACCEPT rules pointed at stale IPs (e.g. `172.18.0.6` while the container moved to `.10`).

## Diagnose (one ssh)

```bash
ssh -i ~/.ssh/omv_id_rsa tbaltzakis@100.74.191.58 '
  # 1. Is the port listening? (docker-proxy)
  ss -tln | grep -E ":(8010|8090|7867) "
  # 2. What does nat DNAT say the port maps to?
  sudo -n iptables -t nat -L DOCKER -n | grep dpt:8010
  # 3. Does filter DOCKER have an ACCEPT for that container IP:port?
  sudo -n iptables -L DOCKER -n | grep 172.17.0.2
'
```

Mismatch between (2) target and (3) ACCEPT = stale rules.

## Audit tool

`scripts/docker_port_audit.py` — compares every published port's nat-DNAT target against filter-DOCKER ACCEPT rules over ssh; exits 1 listing drifted ports. Run: `python3 scripts/docker_port_audit.py`.

## Heal

```bash
ssh -i ~/.ssh/omv_id_rsa tbaltzakis@100.74.191.58 \
  'docker restart <container> [<container>...]'
```

Container restart re-programs both nat + filter rules for its ports (verified: all three dead routes recovered in ~10s). Do NOT hand-edit the `DOCKER` chain — Docker owns it and rebuilds on daemon events; `DOCKER-USER` is the only user chain (Docker docs: moby/moby iptables model).

If MANY ports are stale, `systemctl restart docker` rebuilds everything but restarts all containers — prefer per-container restarts.

## Tunnel layer (cloudflared-omv)

- Remotely-managed tunnel (TUNNEL_TOKEN); ingress config lives in **Cloudflare dashboard/API**, not local files. Tunnel ID `a474360d-b7a5-4677-9c33-788adaf1f2ed`, routes: cloud→:11000, office→:9980, signal→:8090, push→:7867 all origin `http://192.168.1.200:<port>`; **matlab-api→`http://matlab-python-api:8000`** (container name — see hairpin note below).
- Update via cloudflare MCP `execute`: `PUT /accounts/{accountId}/cfd_tunnel/{tunnelId}/configurations` with full `config.ingress` array (must include the catch-all `http_status:404` last). Local CF_API_TOKEN in .env lacks tunnel scope — use the MCP.
- `192.168.1.200` is a secondary IP on omv's eth0 — host-published ports are reachable through it ONLY when the filter ACCEPT rule is fresh.
- Container-to-container alternative: `docker network connect cloudflared_default <container>` then point ingress at `http://<container>:<port>` — bypasses host iptables entirely.

## Hairpin failure mode (hit 2026-12-06, matlab-api ~hours outage)

If the origin container is attached to `cloudflared_default` (same bridge as cloudflared-omv) AND ingress still points at the host-published port (`192.168.1.200:<port>`), requests die with cloudflared log `Incoming request ended abruptly: context canceled`. Cause: cloudflared's SYN hits PREROUTING DNAT → container IP on the SAME bridge → FORWARD chain → Docker's ACCEPT rule requires `in != <that bridge>` → DROP. Host-local `curl 192.168.1.200:<port>` still returns 200 (OUTPUT path), other hostnames keep working — signature is one dead hostname only.

Diagnose: from a throwaway container on `cloudflared_default` (`docker run --rm --network cloudflared_default redis:7-alpine sh -c "wget …"`), compare the dead port vs a working one — dead times out, working returns.

Fix (chosen): repoint that ingress rule to `http://<container>:<port>` — container-name DNS on the shared bridge, immune to host iptables AND container IP changes. Do NOT `docker network disconnect` as a fix if it's the container's only network.

## matlab-python-api specifics

- Plain `docker run` container (no compose), published `8000→8010`, attached to `cloudflared_default` (its only network — ingress points at the container name `matlab-python-api:8000` since 2026-12-06). After each recreate verify `docker inspect matlab-python-api` still shows `cloudflared_default`; if it was recreated on plain `bridge`, re-run `docker network connect cloudflared_default matlab-python-api`.
- Local check: `curl http://localhost:8010/api/products?limit=1` on omv.
