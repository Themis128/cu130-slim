#!/usr/bin/env bash
# li_engagement_ledger.sh — LinkedIn engagement act ledger.
#
# The watchlist worker (app/worker/tasks/linkedin_engagement.py) journals
# EVERY act to analytics_events (event_type='linkedin_engagement',
# meta_data->>'action' in reaction|comment|org_reaction) — NOT to
# engagement_actions. Querying engagement_actions for LinkedIn watchlist
# acts returns nothing and has caused false "lane dead" diagnoses
# (verified 2026-12-10).
#
# Read-only. Run from repo root or anywhere — uses docker compose exec.
set -eu
cd /home/tbaltzakis/cu130-slim 2>/dev/null || cd /mnt/c/Users/tbaltzakis/cu130-slim

docker exec social-postgres psql -U social_user -d social_automation -t -A -F" | " -c "
select 'acts_24h:'||coalesce(meta_data->>'action','?'), count(*),
       'latest='||coalesce(to_char(max(occurred_at) at time zone 'UTC','MM-DD HH24:MI'),'-')
from analytics_events
where event_type='linkedin_engagement' and occurred_at >= now() - interval '24 hours'
group by 1 order by 1"

echo "---"

docker exec social-postgres psql -U social_user -d social_automation -t -A -F" | " -c "
select 'acts_7d:'||coalesce(meta_data->>'action','?'), count(*)
from analytics_events
where event_type='linkedin_engagement' and occurred_at >= now() - interval '7 days'
group by 1 order by 1"

echo "---"

docker exec social-postgres psql -U social_user -d social_automation -t -A -F" | " -c "
select 'today:'||coalesce(meta_data->>'action','?'), count(*)
from analytics_events
where event_type='linkedin_engagement'
  and occurred_at >= date_trunc('day', now() at time zone 'UTC') at time zone 'UTC'
group by 1 order by 1"

echo "---"
echo "Budget context: member reaction cap ~10/day, comment ~3/day,"
echo "org_reaction ~3/day (warmup-scaled post-restriction). Zero acts in"
echo "24h can mean budgets spent OR rate_limited circuit — check"
echo "li_session_status.sh before assuming breakage."
