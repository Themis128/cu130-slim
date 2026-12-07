#!/usr/bin/env bash
# newsletter_urn_autoset.sh — self-completes the LinkedIn newsletter chain.
# Runs from cron every 15 min. While the :9225 sidecar session is dead it
# exits silently; once the heal lane restores a logged-in session it
# discovers the fsd_contentSeries URN, writes LINKEDIN_NEWSLETTER_SERIES_URN
# to deploy/socialauto-standalone/.env, recreates social-worker-default,
# fires the subscriber sync once for immediate verification, then marks
# itself done and becomes a no-op.
set -u

REPO=/home/tbaltzakis/cu130-slim
COMPOSE_FILE="$REPO/deploy/socialauto-standalone/docker-compose.yml"
ENV_FILE="$REPO/deploy/socialauto-standalone/.env"
DONE=/home/tbaltzakis/.cache/li-urn-autoset.done
DOCKER="docker.exe"

[ -f "$DONE" ] && exit 0

# Discover the URN inside social-api (has httpx + stack-ops:9225 reach).
# Gate on logged_in so we do not hammer LinkedIn during the IP-429 cooldown.
URN=$($DOCKER compose -f "$COMPOSE_FILE" exec -T social-api python - <<'PY' 2>/dev/null
import asyncio, os, httpx

PAGES = [
    "https://www.linkedin.com/mynetwork/network-manager/newsletters/",
    "https://www.linkedin.com/mynetwork/discover-hub/newsletters/",
    "https://www.linkedin.com/newsletters/",
]
EXPR = """(() => {
  const ids = new Set();
  const re = /fsd_contentSeries(?::|%3A)(\\d+)/g;
  for (const a of document.querySelectorAll('a[href]')) {
    let m; while ((m = re.exec(a.href)) !== null) ids.add(m[1]);
  }
  const html = document.documentElement.innerHTML || '';
  let m; while ((m = re.exec(html)) !== null) ids.add(m[1]);
  return {url: location.href, ids: [...ids]};
})()"""

async def m():
    base = os.environ.get("LINKEDIN_BROWSER_SIDECAR_URL", "http://stack-ops:9225")
    async with httpx.AsyncClient(base_url=base, timeout=30) as c:
        h = await c.get("/health")
        j = h.json() if h.status_code < 400 else {}
        # Gate: only navigate when the session is actually authenticated.
        if "logged_in" in j and not j["logged_in"]:
            return
        if not (j.get("logged_in") or j.get("has_session")):
            return
        for u in PAGES:
            try:
                r = await c.post("/debug/navigate", json={"url": u})
                if r.status_code >= 400:
                    continue
                await asyncio.sleep(6)
                r = await c.post("/debug/eval", json={"expr": EXPR})
                if r.status_code >= 400:
                    continue
                ids = (r.json().get("value") or {}).get("ids") or []
                if ids:
                    print(f"urn:li:fsd_contentSeries:{ids[0]}")
                    return
            except Exception:
                continue

asyncio.run(m())
PY
)

[ -z "$URN" ] && exit 0

# Got a URN — persist it (idempotent), recreate the default worker, fire the
# sync once so the chain is verified now rather than Sunday.
if ! grep -q "^LINKEDIN_NEWSLETTER_SERIES_URN=" "$ENV_FILE"; then
    echo "LINKEDIN_NEWSLETTER_SERIES_URN=$URN" >> "$ENV_FILE"
else
    sed -i "s|^LINKEDIN_NEWSLETTER_SERIES_URN=.*|LINKEDIN_NEWSLETTER_SERIES_URN=$URN|" "$ENV_FILE"
fi

$DOCKER compose -f "$COMPOSE_FILE" up -d social-worker-default >/dev/null 2>&1
sleep 10
$DOCKER compose -f "$COMPOSE_FILE" exec -T social-worker-default python - <<'PY' 2>/dev/null
from app.worker.celery_app import celery_app
celery_app.send_task("app.worker.tasks.newsletter_subs.run_newsletter_subscriber_sync")
print("sync task dispatched")
PY

mkdir -p "$(dirname "$DONE")"
touch "$DONE"
echo "$(date -Iseconds) autoset complete: $URN -> $ENV_FILE; worker recreated; sync fired"
