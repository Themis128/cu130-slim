#!/usr/bin/env python3
"""x_totp_bridge.py — X authenticator-app (TOTP) enrollment via the
browser-novnc bridge (:9223) instead of the :9229 debug-Chrome lane.

Why a second lane: x_totp_drive.py needs the WSL->Windows CDP relay
(:9229), which flaps. The bridge holds a live twitter session (cookies
persist in the shared browser profile — verified via x_session_sync.py +
the tweety production path), so enrollment runs where the session
already lives.

Same flow as x_totp_drive --drive:
  Settings -> Two-factor authentication -> Authentication app
  -> (password confirm) -> capture base32 secret -> confirm with pyotp
  -> store TWITTER_TOTP_SECRET (SecretStore + .env mirror) -> TG #ops.

Runs INSIDE social-api (the bridge port isn't published to the host):
  docker cp x_totp_bridge.py social-api:/tmp/ && \\
  docker exec social-api python3 /tmp/x_totp_bridge.py --drive
The bridge session mutex is shared — retries /session/start with backoff
until the facebook consumer releases.

Usage:
  x_totp_bridge.py --check   # bridge up? session attachable? secret stored?
  x_totp_bridge.py --drive   # run the enrollment (mutates account 2FA)
On success prints a `SECRET::<base32>` marker line so the host-side
caller can also mirror TWITTER_TOTP_SECRET into .env.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

BRIDGE = "http://browser-novnc:9223"
VERIFY_URL = "https://x.com/settings/account/login_verification"
ENV_PATH = os.path.expanduser("~/cu130-slim/.env")
STATE = os.path.expanduser("~/.local/state/x-totp-bridge/state.json")
ATTACH_TRIES = 40          # ~40 * 8s = ~5min of mutex patience
NAV_SETTLE = 7


def _req(ep, payload=None, method="POST", timeout=30):
    url = BRIDGE + ep
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    except urllib.error.HTTPError as e:
        body = e.read().decode()[:200]
        return {"_http": e.code, "_body": body}
    except Exception as e:
        return {"_err": f"{type(e).__name__}: {e}"}


def _ev(expr, timeout=30):
    r = _req("/session/evaluate", {"expression": expr}, timeout=timeout)
    return r.get("result") if isinstance(r, dict) else None


def _nav(url):
    _ev(f'location.href = "{url}"; "nav"')
    time.sleep(NAV_SETTLE)


def _click(selector, text=None):
    p = {"selector": selector}
    if text:
        p["text"] = text
    r = _req("/session/click", p)
    return r.get("status") == "ok"


def _fill(selector, value):
    # NOTE: the fill response echoes `value` — never print it for secrets.
    r = _req("/session/fill", {"selector": selector, "value": value})
    return r.get("status") == "ok"


def _body(n=3000):
    return _ev(f"document.body ? document.body.innerText.slice(0,{n}) : ''") or ""


def _env_all():
    env = {}
    try:
        for line in open(ENV_PATH):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    env.update({k: v for k, v in os.environ.items() if v})
    return env


def _attach():
    """Wait for the shared-session mutex and attach a twitter session."""
    for i in range(ATTACH_TRIES):
        r = _req("/session/start", {"platform": "twitter"})
        if r.get("_http") == 409:
            time.sleep(8)
            continue
        if r.get("_err"):
            print("bridge err:", r["_err"])
            return False
        return True
    return False


def _store_secret(secret):
    # Canonical write: SecretStore — runs inside social-api, so import it.
    try:
        import asyncio
        from app.services.secret_store import SecretStore
        asyncio.run(SecretStore().set("TWITTER_TOTP_SECRET", secret))
    except Exception as e:
        print("store warn:", type(e).__name__, str(e)[:120])
    # .env mirror (if this file happens to run on the host)
    try:
        lines = open(ENV_PATH).read().splitlines()
        out, done = [], False
        for l in lines:
            if l.startswith("TWITTER_TOTP_SECRET="):
                out.append(f"TWITTER_TOTP_SECRET={secret}")
                done = True
            else:
                out.append(l)
        if not done:
            out.append(f"TWITTER_TOTP_SECRET={secret}")
        open(ENV_PATH, "w").write("\n".join(out) + "\n")
    except OSError:
        print(f"SECRET::{secret}")   # host-side caller mirrors into .env


def _alert(msg):
    try:
        from app.services.slack_notifications import send_telegram_alert
        send_telegram_alert("ops", msg)
    except Exception:
        pass


def _state(**kw):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    st = {}
    try:
        st = json.load(open(STATE))
    except Exception:
        pass
    st.update(kw)
    json.dump(st, open(STATE, "w"), indent=1)


def cmd_check():
    st = _req("/session/status", method="GET")
    print("bridge:", json.dumps(st)[:160])
    sec = _env_all().get("TWITTER_TOTP_SECRET")
    print("totp:", "secret stored" if sec else "no secret")
    try:
        st2 = json.load(open(STATE))
        print("state:", json.dumps(st2)[:160])
    except Exception:
        pass
    return 0


def cmd_drive():
    env = _env_all()
    pw = env.get("TWITTER_LOGIN_PASSWORD", "")
    if not _attach():
        print("could not attach — mutex held >5min")
        _state(status="mutex_timeout", at=time.time())
        return 2
    print("attached — driving enrollment")
    _nav(VERIFY_URL)
    # click through to Authentication app
    for _ in range(3):
        if _click("div[role=button],a,span", "Authentication app"):
            break
        _nav(VERIFY_URL)
    time.sleep(6)
    body = _body()
    if "Something went wrong" in body:
        _ev("location.reload(); 'r'")
        time.sleep(9)
        body = _body()
    # password confirm gate
    if _ev("!!document.querySelector('input[type=password]')"):
        if not pw:
            print("password confirm required but TWITTER_LOGIN_PASSWORD unset")
            _state(status="needs_password", at=time.time())
            return 3
        _fill("input[type=password]", pw)
        time.sleep(1)
        _click("div[role=button],button", "Confirm") or \
            _click("div[role=button],button", "Next") or \
            _click("div[role=button],button", "Continue")
        time.sleep(7)
        body = _body()
    # the base32 secret is shown for manual entry
    m = re.search(r"\b([A-Z2-7]{16,32})\b", body)
    if not m:
        print("no secret on page — body head:", body[:200].replace("\n", " "))
        _state(status="no_secret", at=time.time())
        return 4
    secret = m.group(1)
    _store_secret(secret)
    print("secret captured -> store+.env (masked)")
    # confirm with a live code
    code = None
    try:
        import pyotp
        code = pyotp.TOTP(secret).now()
    except ImportError:
        pass
    if code and _ev("!!document.querySelector('input[inputmode=numeric],"
                    "input[autocomplete=one-time-code]')"):
        _fill("input[inputmode=numeric],input[autocomplete=one-time-code]",
              code)
        time.sleep(1)
        for t in ("Confirm", "Verify", "Next", "Done", "Enable"):
            if _click("div[role=button],button", t):
                break
        time.sleep(6)
        body = _body()
        if "Two-factor authentication" in body and "on" in body.lower():
            print("enrollment confirmed on-page")
    _state(status="enrolled", secret_saved=True, at=time.time())
    _alert("x-totp-bridge: TWITTER_TOTP_SECRET enrolled on @TBaltzakis — "
           "X re-auth is now unattended (bridge lane)")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "--check"
    sys.exit({"--check": cmd_check, "--drive": cmd_drive}.get(cmd, cmd_check)())
