#!/usr/bin/env python3
"""bridge_drive.py — minimal X-Platform-aware driver for the browser bridges.

The 409 busy-hold: every bridge page touch re-extends the owning platform's
hold (900s interactive). Untagged calls get 409 while any lane is active;
calls tagged with X-Platform: <platform> pass in ~0.1s. Full mechanics in
bridge-session-ops SKILL.md. Host-side or container-side: pass --bridge.

Usage:
    bridge_drive.py --bridge http://browser-novnc-adhoc:9224 --platform facebook nav <url>
    bridge_drive.py ... eval '<js expression>'
    bridge_drive.py ... shot /tmp/out.png
    bridge_drive.py ... info
"""
import argparse
import base64
import json
import time
import urllib.error
import urllib.request


def call(bridge, plat, path, data=None, timeout=40, retries=6):
    for attempt in range(retries):
        headers = {"Content-Type": "application/json", "X-Platform": plat}
        r = urllib.request.Request(
            bridge + path,
            data=json.dumps(data).encode() if data is not None else None,
            headers=headers,
            method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(r, timeout=timeout) as f:
                raw = f.read()
                try:
                    return json.loads(raw)
                except Exception:
                    return {"raw": raw}
        except urllib.error.HTTPError as e:
            if e.code == 409 and attempt < retries - 1:
                time.sleep(25)
                continue
            return {"error": f"HTTP {e.code}: " + e.read()[:200].decode("utf-8", "replace")}
        except Exception as e:
            if attempt < retries - 1:
                time.sleep(10)
                continue
            return {"error": str(e)[:150]}
    return {"error": "retries exhausted"}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--bridge", default="http://browser-novnc-adhoc:9224")
    p.add_argument("--platform", default="facebook")
    p.add_argument("cmd", choices=["nav", "eval", "shot", "info"])
    p.add_argument("arg", nargs="?")
    a = p.parse_args()

    if a.cmd == "nav":
        print(str(call(a.bridge, a.platform, "/session/navigate",
                       {"url": a.arg}))[:300])
    elif a.cmd == "eval":
        print(str(call(a.bridge, a.platform, "/session/evaluate",
                       {"expression": a.arg}))[:2000])
    elif a.cmd == "info":
        print(str(call(a.bridge, a.platform, "/session/page-info"))[:500])
    elif a.cmd == "shot":
        r = call(a.bridge, a.platform, "/session/screenshot")
        if isinstance(r, dict) and r.get("raw"):
            open(a.arg or "/tmp/shot.png", "wb").write(r["raw"])
            print("saved", a.arg or "/tmp/shot.png")
        elif isinstance(r, dict) and r.get("screenshot"):
            open(a.arg or "/tmp/shot.png", "wb").write(
                base64.b64decode(r["screenshot"]))
            print("saved", a.arg or "/tmp/shot.png")
        else:
            print(str(r)[:300])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
