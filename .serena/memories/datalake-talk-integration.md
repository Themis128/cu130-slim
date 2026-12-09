# Datalake ↔ Nextcloud Talk integration (owner directive 2026-12-09)

Serena must IMPLEMENT the datalake integration with Nextcloud Talk for
reporting + data analytics purposes:
- datalake insights (datalake-insights lane outputs, funnel/engagement/channel
  analytics) surface into Talk rooms — reports delivered where the owner
  actually reads them (reporting-via-cloudless mandate's comms layer)
- analytics queryability through Talk: the ops rooms should carry scheduled
  report digests, anomaly alerts with data backing, and drill-down links
- the plumbing already half-exists: NEXTCLOUD_TALK_ROOM (ops), ROOM_ALERTS,
  ROOM_CHANGELOG env slots + the talk notify lane in SocialAuto — the
  implementation extends them from alert-only to full reporting payloads
- pairs with company_brain: findings journal to brain, digests render to Talk

## Implementation state 2026-12-09

SHIPPED (this branch): `app/services/talk_digest.py` — pure renderer
(`render_digest`, unit-tested) + async collectors (`collect_digest_data` —
follower deltas 7d per platform, engagement acts 24h, publish counts 24h/7d,
queue depth, failure anomalies 24h with drill-down links) + `post_talk_digest`
/`run_talk_digest_for_all_teams`. Beat `talk-datalake-digest` 07:45 daily on
the reports queue; task module `app/worker/tasks/talk_digest.py`; watcher
governance inherited from the central watchdog_gate. Deploy: pull worker
images once merged — no new env slots needed (reuses NEXTCLOUD_TALK_ROOM).

STILL OPEN: interactive analytics queryability through Talk (bot command
replies — the inbound webhook lane exists in talk_bridge but no query
commands yet); the anomaly real-time alerter beyond the digest section.

## Anomaly alerter + bot queryability 2026-12-09 (PR #3301, stacked)

`app/services/talk_anomaly_alerter.py` — real-time lane: engagement failure
spikes (last-hour >= 5 AND >= 3x trailing-24h hourly baseline) + publish
failure bursts (>= 3/hr); Redis-deduped 6h per signature (fails open);
posts into the Talk ALERTS room via post_to_talk(purpose="alerts") with
counts + drill-down links. Beat `talk-anomaly-alerts` */30min on reports
queue. Bot commands: `analytics` renders the live digest inline as the bot
reply (true queryability), `report` queues the digest task. Team model is
`app.models.user.Team` — there is NO app.models.team module.
