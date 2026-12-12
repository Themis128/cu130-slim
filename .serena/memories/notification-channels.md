# Notification channels + platform email mandate (owner directive 2026-12-09)

Serena must CHECK ALL relevant notification channels and emails about the
platforms, and ACT accordingly — not just observe. Channels of record:
- Telegram private channels: #critical 4389402878 (P1), #ops 4429103353 (P2),
  #intel 4362141941 (P3), #digest 4363123500 (P4) — see telegram-alert-ops
- Mailbox tbaltzakis@cloudless.gr: SocialAuto ops health / strategy brief /
  monetization / daily reports, LinkedIn ad reports, shop-online credit digest,
  OMV maintenance + pending-config notices — see daily-report-triage
- ntfy lane + Slack surfaces where the estate posts alerts
Acting accordingly means: classify real-failure vs stale/platform-limit,
dispatch the owning specialist lane per the routing table, journal findings
back into serena memory. Silence is a failure mode — a channel with no recent
heartbeat is itself a finding.

2026-12-12 — the automated arm of this directive is `notify-brain-ops`:
`notify_ingest.py` (WSL cron */30) sweeps ops_incidents (escalated/stale-open),
open ntfy clusters, and watcher liveness (gmail estate, domain mail, report
delivery), dedupes (7d TTL) and stages `### notify-*` actionable items into
`meta-brain-ledger` for the MetaBrainTick to delegate. Status:
`notify_brain_status.py` (ARMED/STALE/DEAD). Battle-tested live the same
day: synthetic ntfy alert reached the brain's 00:23 tick and was triaged
closed; chain is publish → digest → stage → delegate → TG digest.
