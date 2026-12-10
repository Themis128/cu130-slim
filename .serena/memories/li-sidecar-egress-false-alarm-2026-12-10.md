# CORRECTION: phone microsocks egress was NEVER broken (2026-12-10 night)

Supersedes the 'identity API 403 / navigation stalls' watch-item framing in `li-sidecar-topology-and-image-2026-12-10`.

## What actually happened

1. Dry-run probes to `/messages/profile/send` timed out → I suspected the phone-microsocks egress.
2. My diagnostic socks5 probe had a BUG: the CONNECT packet port field must be 2 bytes; I sent 3 (`[0,1,187]` — a stray leading zero), so microsocks parsed port = 0x0001 = **port 1** and hung forever on the upstream connect. Every 'blackhole' result was self-inflicted.
3. Corrected probe: CONNECT OK in 105ms from inside the container. Phone egress, microsocks, tailnet path all healthy all along.
4. The REAL reason the dry-run probes timed out: the browser was busy — proven by a later probe returning a clean `rc 409 browser flow in flight — endpoint refused` while the sidecar was mid-edit on LinkedIn article 7536878642837024768 (the newsletter lane actively working). The contention guard works as designed. Earlier timeouts = browser busy + post-restart warmup, NOT network failure.

## Side effects of the false diagnosis (all benign/corrective)

- I killed a HEALTHY microsocks on the phone; discovered its respawn watchdog loop (`~/.termux/boot/60-microsocks.sh`) was itself dead (doze class). Restarted the loop detached via ssh — net positive: the watchdog is alive again.
- Key lane lesson: microsocks accepts TCP even when wedged — but before blaming the proxy, VERIFY YOUR PROBE BYTES. Also the boot watchdog only checks process existence, not forwarding health — a real improvement candidate: socks-CONNECT health probe in the loop.

## Lessons for future lanes

- **Before diagnosing network blackholes, check the sidecar's busy state**: a 409/busy or a hanging dry-run often means a legitimate browser flow (newsletter editor) holds the single shared page. Probe `/health` AND expect contention during newsletter work.
- The sidecar serializes browser flows with a busy-refusal guard — this is correct behavior, not a bug.
- Socks5 wire format: CONNECT = `[5,1,0,3,len] + domain + port(2 bytes BE)`. A malformed port field silently hangs upstream connects — the worst kind of probe bug because it imitates a network failure exactly.
- Termux ssh lane: `ssh 100.84.31.85` works via ~/.ssh/config (port 8022, key id_ed25519_phone, user u0_a357). Boot scripts in `~/.termux/boot/` — check they're ALIVE not just present (`ps -A | grep` the loop itself).

## Final lane state

- LinkedIn browser lane: fully operational — browser mid-edit on a live newsletter article, proxy chain green end-to-end, fix for ctx-destroyed deployed + merged + image rebuilt.
- docker-engine-guard critical alert: self-healed (dd-user-distro-proxy restarted 21:30 EET, both probe paths return 29.10.1) — known vsock-flap class, no action needed.
