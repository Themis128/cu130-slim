#!/usr/bin/env python3
"""adhoc_transplant.py — transplant a platform session from the shared
browser-novnc bridge onto the uncontended browser-novnc-adhoc lane (:9224).

WHY: the shared bridge is owned by poller lanes (messenger etc.) — every
page touch re-extends their X-Platform busy-hold, so multi-minute console
drives get re-steered mid-work. The adhoc instance is a second bridge with
its own profile volume: zero contention. Cookie transplant verified
2026-12-10 (facebook session → developers.facebook.com SSO, no checkpoint).

Runs INSIDE social-api (docker-net names). Usage:

    docker cp .devin/skills/bridge-session-ops/scripts/adhoc_transplant.py social-api:/tmp/
    docker exec social-api python /tmp/adhoc_transplant.py facebook
    docker exec social-api python /tmp/adhoc_transplant.py facebook --verify-url https://developers.facebook.com/

Steps it performs:
  1. pull <platform>_storage_state.json from browser-novnc:/app/cookies
     (refresh with browser-novnc's extract-cookies.py if stale)
  2. /session/start force on the adhoc bridge (X-Platform tagged)
  3. POST /session/cookies with the filtered domain cookies
  4. navigate to --verify-url and report login-wall vs logged-in heuristics
"""
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request

ADHOC = "http://browser-novnc-adhoc:9224"
SOURCE_CONTAINER = "browser-novnc"
DOMAIN_MAP = {
    "facebook": ("facebook.com", "fb.com", "messenger.com", "fbcdn.net",
                 "developers.facebook.com"),
    "instagram": ("instagram.com", "cdninstagram.com"),
    "x": ("x.com", "twitter.com", "twimg.com"),
    "linkedin": ("linkedin.com", "licdn.com"),
    "tiktok": ("tiktok.com", "tiktokv.com"),
}
VERIFY_MAP = {
    "facebook": "https://www.facebook.com/",
    "instagram": "https://www.instagram.com/",
    "x": "https://x.com/home",
    "linkedin": "https://www.linkedin.com/feed/",
    "tiktok": "https://www.tiktok.com/",
}


def call(path, data=None, plat=None, timeout=30):
    headers = {"Content-Type": "application/json"}
    if plat:
        headers["X-Platform"] = plat
    r = urllib.request.Request(
        ADHOC + path,
        data=json.dumps(data).encode() if data is not None else None,
        headers=headers,
        method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(r, timeout=timeout) as f:
            return json.loads(f.read())
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}: " + e.read()[:200].decode("utf-8", "replace")}
    except Exception as e:
        return {"error": str(e)[:150]}


def main() -> int:
    platform = sys.argv[1] if len(sys.argv) > 1 else "facebook"
    verify_url = None
    if "--verify-url" in sys.argv:
        verify_url = sys.argv[sys.argv.index("--verify-url") + 1]
    verify_url = verify_url or VERIFY_MAP.get(platform, "https://www.google.com/")
    domains = DOMAIN_MAP.get(platform, (platform + ".com",))

    state_file = f"{platform}_storage_state.json"
    r = subprocess.run(
        ["docker", "cp", f"{SOURCE_CONTAINER}:/app/cookies/{state_file}",
         f"/tmp/{state_file}"],
        capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        print(f"FAIL: docker cp {state_file}: {r.stderr.strip()[:200]}")
        print("hint: run extract-cookies.py inside browser-novnc first")
        return 1
    state = json.load(open(f"/tmp/{state_file}"))
    cookies = [c for c in state.get("cookies", [])
               if any(d in (c.get("domain") or "") for d in domains)]
    print(f"cookies for {platform} domains: {len(cookies)}")
    if not cookies:
        print("FAIL: no domain cookies in storage state — session dead at source")
        return 1

    print("start:", str(call("/session/start",
          {"platform": platform, "force": True}, plat=platform))[:150])
    time.sleep(5)
    print("inject:", str(call("/session/cookies", {"cookies": cookies},
          plat=platform))[:150])
    time.sleep(2)
    call("/session/navigate", {"url": verify_url}, plat=platform)
    time.sleep(8)
    probe = call("/session/evaluate", {"expression":
        "(()=>({u:location.href,t:document.title,"
        "len:(document.body.innerText||'').length,"
        "wall:/log in|sign in|email or phone/i.test("
        "document.body.innerText||'')}))()"}, plat=platform)
    print("verify:", str(probe)[:300])
    if isinstance(probe, dict) and probe.get("result"):
        res = probe["result"] if isinstance(probe["result"], dict) else {}
        if res and not res.get("wall"):
            print("PASS: session live on adhoc lane")
            return 0
    print("inconclusive — screenshot /session/screenshot for ground truth")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
