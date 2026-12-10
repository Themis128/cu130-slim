#!/usr/bin/env bash
# engagement pipeline status — candidates, actions, sidecar cooldown
set -eu
REPO_ROOT=/home/tbaltzakis/cu130-slim
[ -d "$REPO_ROOT/deploy/socialauto-standalone" ] || REPO_ROOT=/mnt/c/Users/tbaltzakis/cu130-slim
cd "$REPO_ROOT/deploy/socialauto-standalone"
docker compose exec -T social-postgres psql -U social_user -d social_automation -t -A -F" | " -c "
select 'candidates', count(*), count(*) filter (where not scored) || ' unscored' from engagement_candidates
union all
select 'actions:'||status, count(*), '' from engagement_actions group by status order by 1"
docker compose exec -T social-api python3 -c "
import httpx
h=httpx.get('http://linkedin-browser-sidecar:9225/health',timeout=10).json()
print('li-sidecar:', 'rate_limited' if h.get('rate_limited') else 'ready', '| session:', h.get('has_session'))"
