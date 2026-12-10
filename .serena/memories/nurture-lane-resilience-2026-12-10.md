# Nurture lane resilience fix (2026-12-10 evening)

## Verified state before fix
- connections_nurture lane had sent NOTHING since 2026-12-07 (EspoCRM In-Process flips prove it) — 3 days lost silently.
- Cron fired daily 08:30/08:45 (syslog) but zero log lines: preflight loop was silent mid-loop, and morning sidecar state (browser disconnected overnight) failed the 3-min window → whole day lost, no retry, no alert.
- funnel audit same-day: 755 lead_new (699 LinkedIn-only), nurture emails flowing (22 sent 12-07, 23 sent 12-03), human_gate/expired rows are superseded duplicates BY DESIGN — approval lane is healthy, do not 'fix' it.
- The one draft agency_proposal (test@meta.com) is a test artifact, not a stuck client proposal.

## Fix landed — PR #3496 (branch fix/nurture-lane-resilience)
scripts/connections-nurture-daily.sh + newsletter-nurture-daily.sh gained:
- per-attempt preflight logging
- same-day done marker `~/logs/.{name}.done-YYYY-MM-DD` (skip re-invoke)
- flock single-instance guard (overlaps exit, no double-send)
- deduped TG #ops alert on abort/failure via .devin/skills/telegram-alert-ops/scripts/tg_alert.py
Retry cron lanes installed: newsletter 12:30+16:30, connections 12:45+16:45 — free no-ops when morning succeeded. Crontab backup at /tmp/cron.bak (ephemeral — re-derive with `crontab -l` if needed).

## Ops lessons (hard-won, don't relearn)
- `docker exec` python inside worker: killing the host wrapper orphans the container process (keeps running blind) — pipeline output to `| head` also SIGPIPE-kills the wrapper mid-run. Always launch these batches with `setsid nohup ... </dev/null >/dev/null 2>&1 &`.
- Process probes matching cmdline patterns self-match the probe shell — verify with explicit /proc/<pid>/cmdline reads before concluding N instances exist.
- Sidecar evening state (verified 19:00Z): dev sidecar browser_connected=true, has_session=true, page_ok=true, rate_limited=false — the lane is fully functional in the evening; it's the MORNING window that fails.
- Lane re-verified end-to-end: computerades.gr (18:57Z) + ILIAS TASIOS (19:0xZ) real sends, EspoCRM flips confirmed, no double-touch.
- connections_nurture.py rate-limit aware (stops on 429), unresolvable profiles marked In Process with honest reason — don't bypass those guards.
