#!/usr/bin/env python3
"""Meta Account unlock driver for the shared browser bridge (browser-novnc :9223).

Runs the full verified 2026-12-01 lane end-to-end:

  1. /session/start platform=facebook (picks up the saved-profile picker)
  2. "Use another profile" -> classic email+pass form
  3. /session/login with the Meta Account email + password from the secret
     store / .env (never printed)
  4. If Meta shows the push-2FA screen ("tap NN on your other device"):
     reads the live code off the page and prints it so the human can tap the
     matching number in the FB app (or the phone's notification).
  5. Polls until login completes, then verifies c_user/xs cookies.

Why this exists: the credential lanes that used to work (fb_reauth on
:9229, IG-native login, emaillogin links) all collapse when Meta locks the
account or invalidates sessions. This driver survives because the bridge
login helper + a human tap on the trusted phone is the shortest loop.

Usage:
  python3 meta_unlock_bridge.py            # full unlock drive
  python3 meta_unlock_bridge.py --status   # just report session state
  python3 meta_unlock_bridge.py --code     # print current tap-NN code only

Env:
  BRIDGE  default http://localhost:9223
  META_EMAIL default baltzakis.themis@gmail.com
Password resolution order: env FB_PASSWORD -> secret store via social-api
docker exec -> .env FB_PASSWORD. Never echoes the password.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

BRIDGE = os.environ.get("BRIDGE", "http://localhost:9223")
META_EMAIL = os.environ.get("META_EMAIL", "baltzakis.themis@gmail.com")


def _post(path, payload, timeout=95):
    r = urllib.request.Request(
        BRIDGE + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(r, timeout=timeout) as f:
            return json.load(f)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


def ev(expr):
    return _post("/session/evaluate", {"expression": expr}, 25).get("result")


def get_password():
    pw = os.environ.get("FB_PASSWORD")
    if pw:
        return pw
    try:
        out = subprocess.run(
            [
                "docker", "exec", "social-api", "python", "-c",
                "import asyncio,logging;logging.getLogger('sqlalchemy.engine').setLevel(logging.WARNING);"
                "from app.services.secret_store import SecretStore;"
                "print(asyncio.run(SecretStore().get('FB_PASSWORD')) or '')",
            ],
            capture_output=True, text=True, timeout=60,
        )
        for line in out.stdout.splitlines():
            line = line.strip()
            if line and "SELECT" not in line and "INFO" not in line:
                return line
    except Exception:  # noqa: BLE001
        pass
    env = os.path.expanduser("~/cu130-slim/.env")
    if os.path.exists(env):
        for line in open(env):
            if line.startswith("FB_PASSWORD="):
                return line.split("=", 1)[1].strip().strip("'\"")
    return None


def session_status():
    st = _post("/session/status", {}, 15)
    cookies = _post("/session/cookies", {}, 15)
    names = []
    if isinstance(cookies, list):
        names = [c.get("name") for c in cookies]
    elif isinstance(cookies, dict):
        raw = cookies.get("cookies") or cookies.get("result") or []
        names = [c.get("name") for c in raw]
    return st, {"c_user": "c_user" in names, "xs": "xs" in names}


def tap_code():
    """Read the 'tap NN' code off the checkpoint page, if present."""
    txt = ev("(document.body.innerText||'').slice(0,400)") or ""
    import re
    m = re.search(r"tap\s+(\d+)\s+to verify", txt)
    return m.group(1) if m else None


def login(password):
    # classic form needs email+pass inputs; picker -> "Use another profile"
    if not ev("!!document.querySelector('input[name=email]')"):
        coords = ev(
            """(()=>{const els=[...document.querySelectorAll('*')].filter(
            e=>e.children.length===0&&e.innerText&&e.innerText.trim()==='Use another profile');
            if(!els.length)return null;const r=els[0].getBoundingClientRect();
            return {x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)}})()"""
        )
        if coords:
            _post("/session/mouse-click", {"x": coords["x"], "y": coords["y"]}, 20)
            time.sleep(6)
    return _post(
        "/session/login",
        {"username": META_EMAIL, "password": password},
        95,
    )


def main():
    if "--status" in sys.argv:
        st, ck = session_status()
        print("status:", json.dumps(st)[:300])
        print("cookies:", ck)
        return

    pw = get_password()
    if not pw:
        print("FATAL: no Meta password in env/secret-store/.env")
        sys.exit(1)

    start = _post("/session/start", {"platform": "facebook"}, 60)
    print("session:", json.dumps(start)[:200])
    time.sleep(6)

    for attempt in range(3):
        res = login(pw)
        print(f"login[{attempt}]:", json.dumps(res)[:200])
        if res.get("logged_in"):
            _, ck = session_status()
            print("LOGGED_IN cookies:", ck)
            return
        code = tap_code()
        if code:
            print(f"*** TAP {code} on the trusted device (FB app notification) ***")
            for _ in range(24):  # ~2min
                time.sleep(5)
                _, ck = session_status()
                if ck["c_user"]:
                    print("LOGGED_IN after approval")
                    return
                url = ev("location.href") or ""
                if "checkpoint" not in url and "login" not in url:
                    print("advanced:", url[:80])
                    return
            print("approval timed out; retrying login")
        else:
            time.sleep(5)
            print("page:", (ev("(document.body.innerText||'').slice(0,200)") or "")[:200])
    print("FAILED: login did not complete")


if __name__ == "__main__":
    main()
