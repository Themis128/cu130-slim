#!/usr/bin/env python3
"""x_session_login.py — re-capture the X web session via bridge login.

Runs INSIDE social-api (the browser-novnc:9223 bridge is docker-network
only). When X_WEB_* cookies die, a credential login on the bridge mints
fresh auth_token + ct0 — no human needed while TWITTER_LOGIN_USERNAME /
TWITTER_LOGIN_PASSWORD are valid and X doesn't gate on an email code
(lane for that exists via _imap_code in gate_drive).

Flow: /session/start{twitter,force} -> /session/login{user,pass[,code]}
-> GET /session/cookies -> persist auth_token+ct0+jar to SecretStore +
.env mirror -> verify with verify_credentials probe.

  x_session_login.py login     # full drive (from env creds)
  x_session_login.py harvest   # just pull + store cookies from live session
"""
import asyncio
import base64
import json
import os
import sys
import urllib.error
import urllib.request

BRIDGE = os.environ.get("BROWSER_BRIDGE_URL", "http://browser-novnc:9223")
ENV_PATH = os.path.expanduser("/app/.env")  # in-container .env mirror


def _post(path, body, timeout=30):
    r = urllib.request.Request(BRIDGE + path, data=json.dumps(body).encode(),
                               headers={"Content-Type": "application/json"})
    try:
        return json.loads(urllib.request.urlopen(r, timeout=timeout).read())
    except urllib.error.HTTPError as e:
        return {"_http": e.code, "_body": e.read()[:300].decode(errors="replace")}
    except Exception as e:
        return {"_err": str(e)}


def _get(path, timeout=20):
    try:
        return json.loads(urllib.request.urlopen(BRIDGE + path,
                                                 timeout=timeout).read())
    except Exception as e:
        return {"_err": str(e)}


def _store(key, value):
    """Write a secret via SecretStore."""
    async def _w():
        from app.services.secret_store import SecretStore
        await SecretStore().set(key, value)
    asyncio.run(_w())


def _env_mirror(key, value):
    """Update the in-container .env mirror (canonical = secret store)."""
    try:
        lines = open(ENV_PATH).read().splitlines()
    except OSError:
        return
    out, done = [], False
    for l in lines:
        if l.startswith(key + "="):
            out.append(f"{key}={value}")
            done = True
        else:
            out.append(l)
    if not done:
        out.append(f"{key}={value}")
    try:
        open(ENV_PATH, "w").write("\n".join(out) + "\n")
    except OSError:
        pass


def _persist(auth_token, ct0, jar):
    _store("X_WEB_AUTH_TOKEN", auth_token)
    _store("X_WEB_CT0", ct0)
    _store("X_WEB_COOKIES_JSON", json.dumps(jar))
    for k, v in (("X_WEB_AUTH_TOKEN", auth_token), ("X_WEB_CT0", ct0),
                 ("X_WEB_COOKIES_JSON", json.dumps(jar))):
        _env_mirror(k, v)


def harvest():
    r = _get("/session/cookies")
    cookies = r.get("cookies") or r.get("data") or r
    if isinstance(cookies, list):
        jar = {c["name"]: c["value"] for c in cookies if "name" in c}
    elif isinstance(cookies, dict):
        jar = cookies
    else:
        return {"status": "bad_shape", "raw": str(r)[:300]}
    auth, ct0 = jar.get("auth_token"), jar.get("ct0")
    if not auth or not ct0:
        return {"status": "no_auth_cookies", "have": sorted(jar)[:15]}
    _persist(auth, ct0, jar)
    return {"status": "captured", "cookies": len(jar)}


def _scrub(d):
    """Never let the bridge echo secrets back into logs."""
    s = json.dumps(d)
    for k in ("TWITTER_LOGIN_PASSWORD", "TWITTER_LOGIN_USERNAME"):
        v = os.environ.get(k)
        if v:
            s = s.replace(v, "***")
    return json.loads(s)


def _page():
    r = _post("/session/evaluate", {"expression":
        "JSON.stringify({url:location.href,title:document.title,"
        "inputs:[...document.querySelectorAll('input')].map(i=>i.name||i.type),"
        "body:document.body.innerText.slice(0,400)})"})
    try:
        return json.loads(r.get("result", "{}"))
    except Exception:
        return {"raw": r}


def login():
    u = os.environ.get("TWITTER_LOGIN_USERNAME")
    p = os.environ.get("TWITTER_LOGIN_PASSWORD")
    if not u or not p:
        return {"status": "no_creds",
                "how": "TWITTER_LOGIN_USERNAME/PASSWORD missing"}
    import time
    st = _post("/session/start", {"platform": "twitter", "force": True})
    if st.get("_err") or (st.get("_http") or 0) >= 400:
        return {"status": "start_failed", "result": _scrub(st)}
    time.sleep(6)  # let the JF onboarding form render
    page = _page()
    steps = []
    for _ in range(14):  # state machine: fill what's present, click primary
        url = page.get("url", "")
        inputs = page.get("inputs", [])
        body = page.get("body", "")
        if "home" in url or "compose" in body.lower()[:100]:
            steps.append("reached home")
            return {"status": "logged_in", "steps": steps,
                    "harvest": harvest()}
        if "username_or_email" in inputs:
            _post("/session/fill", {"selector":
                  "input[name=username_or_email]", "value": u})
            steps.append("filled username")
            if "password" in inputs:  # JF flow shows both at once
                _post("/session/fill", {"selector":
                      "input[name=password]", "value": p})
                steps.append("filled password")
                _post("/session/click", {"selector": "button",
                                         "text": "Log in"})
                steps.append("clicked Log in")
            else:
                _post("/session/click", {"selector": "button", "text": "Next"})
                steps.append("clicked Next")
        elif "password" in inputs:
            _post("/session/fill", {"selector": "input[name=password]",
                                    "value": p})
            _post("/session/click", {"selector": "button", "text": "Log in"})
            steps.append("filled password + Log in")
        elif "text" in inputs or "email" in inputs:
            # unusual-activity email/phone verification gate
            return {"status": "needs_verification_code", "page": page,
                    "steps": steps,
                    "how": "X wants an email code — read via gmail/imaps lane "
                           "then /session/fill the code + click Next"}
        else:
            # maybe a consent/checkpoint screen — snapshot it
            shot = _get("/session/screenshot")
            return {"status": "unknown_screen", "page": page,
                    "steps": steps, "shot": bool(shot)}
        time.sleep(4)
        page = _page()
    return {"status": "loop_exhausted", "steps": steps, "page": page}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "login"
    print(json.dumps({"login": login, "harvest": harvest}[cmd](),
                     indent=1, default=str))
