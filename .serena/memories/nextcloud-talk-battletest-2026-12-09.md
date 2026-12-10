# Nextcloud Talk battle test 2026-12-09 04:55 EET — PASS with one gap

INFRASTRUCTURE (all verified live externally):
- HPB signaling signal.cloudless.gr/api/v1/welcome → 200 v2.1.1~docker
- STUN binding probes RFC5389 → real mapped IPs via BOTH stun.nextcloud.com:443
  and stun.cloudflare.com:3478 — NAT traversal genuinely working, not just config
- Nextcloud core v35.0.2 healthy (no maintenance/no DB upgrade)
- notify-push LIVE — push.cloudless.gr/test/cookie answers "Missing request header
  token" (correct daemon behavior; auth-gated)
- OCS/spreed endpoints correctly auth-gated (412/998 without creds = right)

STANDING CAVEAT (documented in omv-nextcloud-ops): no external TURN — media fails
for symmetric-NAT peers; needs ISP public IPv4 to fix properly.

GAP FOUND: the talk-bridge service (built ~2026-11 via #2600/#2611 for
FB/IG/LinkedIn messaging→Talk) is ABSENT from the live estate AND from both
compose projects — lost in the memory-cap cleanup waves or never compose-registered.
Decision needed: restore as compose-defined service or accept retirement.
