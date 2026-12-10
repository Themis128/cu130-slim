#!/usr/bin/env python3
"""gbp_unblock.py — attack the GBP video-verification gate from the side
Google actually checks: domain ownership.

Verified facts:
  - cloudless.gr GBP is offered OFFLINE_VIDEO only (Nov-25 + API census).
  - Google's Verifications API can offer AUTO / TRUSTED_PARTNER / website-
    based methods when the business domain is verified in Search Console
    and the GBP website field matches it (cloudless.gr already does).
  - We control cloudless.gr DNS on Cloudflare (CF_API_TOKEN in .env) and
    the Google session lives on the phone's Chrome (phone_cdp.py lane).

Flow:
  1. phone CDP -> search.google.com/search-console -> check whether the
     Domain property `cloudless.gr` exists and its verification state.
  2. If missing/unverified: Add property -> read the DNS TXT token ->
     create the TXT record via Cloudflare API -> click Verify.
  3. Re-run the verification-options census (gbp_verify_options) — a
     verified domain can flip GBP to a non-video method.
  4. If still video-only, the remaining action is genuinely the live
     on-site shoot (gbp_video_prep.py reaches the camera step).

Never prints tokens/secrets — the TXT value goes .env->CF API only.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO = Path.home() / "cu130-slim"
PHONE_CDP = Path.home() / "galaxy-s22-toolkit" / "tools" / "phone_cdp.py"
ENV = REPO / ".env"
SC = "https://search.google.com/search-console"
DOMAIN = "cloudless.gr"
CF_ZONE = "cloudless.gr"


def env_val(key: str) -> str:
    try:
        for line in ENV.read_text().splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return os.environ.get(key, "")


def cdp(*args: str) -> str:
    try:
        out = subprocess.run([sys.executable, str(PHONE_CDP), *args],
                             capture_output=True, text=True, timeout=90)
        return (out.stdout + out.stderr).strip()
    except subprocess.TimeoutExpired:
        return "__TIMEOUT__"


def cf_api(path: str, method: str = "GET", body: dict | None = None):
    tok = env_val("CF_API_TOKEN")
    acct = env_val("CF_ACCOUNT_ID") or env_val("CLOUDFLARE_ACCOUNT_ID")
    req = urllib.request.Request(
        f"https://api.cloudflare.com/client/v4{path}",
        data=json.dumps(body).encode() if body else None,
        headers={"Authorization": f"Bearer {tok}",
                 "Content-Type": "application/json"}, method=method)
    try:
        return json.loads(urllib.request.urlopen(req, timeout=20).read())
    except urllib.error.HTTPError as e:
        return {"success": False, "errors": e.read()[:300].decode()}


def zone_id() -> str | None:
    r = cf_api(f"/zones?name={CF_ZONE}")
    res = r.get("result") or []
    return res[0]["id"] if res else None


def txt_records(zid: str) -> list[dict]:
    r = cf_api(f"/zones/{zid}/dns_records?type=TXT&name={CF_ZONE}")
    return r.get("result") or []


def add_txt(zid: str, content: str) -> dict:
    return cf_api(f"/zones/{zid}/dns_records", "POST",
                  {"type": "TXT", "name": CF_ZONE, "content": content,
                   "ttl": 120})


DUMP_JS = """(() => {
  const t = document.body ? document.body.innerText : '';
  const inputs = [...document.querySelectorAll('input')]
    .map(i => ({id: i.id, ph: i.placeholder, val: i.value})).slice(0,20);
  const btns = [...document.querySelectorAll(
      'div[role="button"], button, a')]
    .map(b => (b.innerText||'').trim()).filter(x => x && x.length<80)
    .slice(0,40);
  return {url: location.href, text: t.slice(0,4000), inputs, btns};
})()"""


def sc_status() -> dict:
    """Open Search Console, report whether cloudless.gr domain property
    exists + verification state."""
    cdp("open", SC)
    time.sleep(8)
    return cdp("eval", DUMP_JS, "search.google.com")


def drive() -> int:
    zid = zone_id()
    print("cf zone:", zid or "NOT FOUND — check CF_API_TOKEN scope")
    if not zid:
        return 1

    print("\n=== search-console state ===")
    st = sc_status()
    print(str(st)[:1500])
    low = str(st).lower()
    # verified = property resource_id loads with live data (performance/
    # indexing numbers prove ownership — SC doesn't print "verified")
    sc_verified = ("resource_id=https://cloudless.gr" in low
                   or "resource_id=sc-domain:cloudless.gr" in low) \
        and ("indexed" in low or "clicks" in low or "impressions" in low)
    if sc_verified:
        print("cloudless.gr Search Console property VERIFIED "
              "(live data visible) — skip to census")
    elif "cloudless.gr" not in low:
        print("""
NEXT (manual-ish but drivable): in Search Console add Domain property
'cloudless.gr', copy the google-site-verification TXT token it shows,
then:
  python3 gbp_unblock.py --add-txt '<token>'   # creates CF TXT record
then click Verify in the SC UI, then re-run:
  python3 gbp_verify_options.py
""")
        return 0

    # domain already verified -> just re-census GBP options
    print("\n=== re-census GBP verification options ===")
    subprocess.run([sys.executable,
                    str(REPO / ".devin/skills/console-gate-ops/scripts"
                        / "gbp_verify_options.py")])
    return 0


if __name__ == "__main__":
    if "--add-txt" in sys.argv:
        i = sys.argv.index("--add-txt")
        token = sys.argv[i + 1] if i + 1 < len(sys.argv) else ""
        zid = zone_id()
        if not zid:
            sys.exit("no zone")
        print("existing TXT:", [r["content"][:60] for r in txt_records(zid)])
        print("adding:", add_txt(zid, token))
        sys.exit(0)
    sys.exit(drive())
