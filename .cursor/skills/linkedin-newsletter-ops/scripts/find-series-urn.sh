#!/usr/bin/env bash
# Print the newsletter series URN needed for LINKEDIN_NEWSLETTER_SERIES_URN.
# Navigates the sidecar session to the creator's newsletters manager and
# extracts urn:li:fsd_contentSeries:<id> from the rendered page via /debug/eval.
set -eu
cd /home/tbaltzakis/cu130-slim
docker compose -f deploy/socialauto-standalone/docker-compose.yml exec -T social-api python - <<'PYEOF'
import asyncio
import json
import os
import re

import httpx

PAGES = [
    "https://www.linkedin.com/mynetwork/network-manager/newsletters/",
    "https://www.linkedin.com/mynetwork/discover-hub/newsletters/",
    "https://www.linkedin.com/newsletters/",
]

# Pull every fsd_contentSeries id visible in anchors + raw HTML.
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


async def main() -> int:
    base = os.environ.get("LINKEDIN_BROWSER_SIDECAR_URL", "http://stack-ops:9225")
    found: dict[str, str] = {}
    async with httpx.AsyncClient(base_url=base, timeout=120) as c:
        for url in PAGES:
            r = await c.post("/debug/navigate", json={"url": url})
            if r.status_code >= 400:
                print(f"navigate {url}: HTTP {r.status_code}")
                continue
            await asyncio.sleep(6)
            resp = await c.post("/debug/eval", json={"expr": EXPR})
            if resp.status_code >= 400:
                print(f"eval {url}: HTTP {resp.status_code}")
                continue
            val = resp.json().get("value") or {}
            for sid in val.get("ids") or []:
                found.setdefault(sid, val.get("url") or url)
    if not found:
        print("NO fsd_contentSeries URN found — session may be dead or no")
        print("newsletter exists. Check check-session.sh, then open")
        print("https://www.linkedin.com/mynetwork/network-manager/newsletters/")
        return 1
    print("\nSet this in .env + the cloudless-secrets sync source:")
    for sid, src in found.items():
        print(f"  LINKEDIN_NEWSLETTER_SERIES_URN=urn:li:fsd_contentSeries:{sid}   # found on {src}")
    return 0


raise SystemExit(asyncio.run(main()))
PYEOF
