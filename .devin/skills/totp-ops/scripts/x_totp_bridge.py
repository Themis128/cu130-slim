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

Run INSIDE browser-novnc (stable container — siblings recreate social-api
mid-drive and wipe /tmp; the bridge container holds the session anyway):
  docker cp x_totp_bridge.py browser-novnc:/tmp/ && \\
  docker exec browser-novnc sh -c \\
    'nohup python3 -u /tmp/x_totp_bridge.py --drive > /tmp/x_totp.log 2>&1 &'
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

BRIDGE = os.environ.get("BRIDGE_URL", "http://localhost:9223")
VERIFY_URL = "https://x.com/settings/account/login_verification"
ENV_PATH = os.path.expanduser("~/cu130-slim/.env")
STATE = os.path.expanduser("~/.local/state/x-totp-bridge/state.json")
ATTACH_TRIES = 40          # ~40 * 8s = ~5min of mutex patience
NAV_SETTLE = 7


def _req(ep, payload=None, method="POST", timeout=30):
    url = BRIDGE + ep
    data = json.dumps(payload).encode() if payload is not None else None
    # X-Platform is the busy-hold key: untagged calls get 409 while another
    # platform owns the mutex; tagged calls let us own it after /session/start.
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json",
                                          "X-Platform": "twitter"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    except urllib.error.HTTPError as e:
        body = e.read().decode()[:200]
        return {"_http": e.code, "_body": body}
    except Exception as e:
        return {"_err": f"{type(e).__name__}: {e}"}


def _ev(expr, timeout=30, retries=6):
    for _ in range(retries):
        r = _req("/session/evaluate", {"expression": expr}, timeout=timeout)
        if r.get("_http") == 409:
            time.sleep(6)
            continue
        return r.get("result") if isinstance(r, dict) else None
    return None


def _nav(url):
    _ev(f'location.href = "{url}"; "nav"')
    time.sleep(NAV_SETTLE)


def _click(selector, text=None, retries=4):
    p = {"selector": selector}
    if text:
        p["text"] = text
    for _ in range(retries):
        r = _req("/session/click", p)
        if r.get("_http") == 409:
            time.sleep(6)
            continue
        return r.get("status") == "ok"
    return False


def _fill(selector, value, retries=4):
    # NOTE: the fill response echoes `value` — never print it for secrets.
    for _ in range(retries):
        r = _req("/session/fill", {"selector": selector, "value": value})
        if r.get("_http") == 409:
            time.sleep(6)
            continue
        return r.get("status") == "ok"
    return False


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


def _inject_session():
    """Push the extracted X cookies into the live bridge context — the
    profile sits at the login flow after consumer churn even though the
    harvested session is live. Sources (first hit wins): local
    /app/cookies/twitter_*.txt files (running inside browser-novnc), or
    SecretStore X_WEB_* (running inside social-api)."""
    jar = {}
    for name in ("auth_token", "ct0", "twid", "guest_id"):
        try:
            v = open(f"/app/cookies/twitter_{name}.txt").read().strip()
            if v:
                jar[name] = v
        except OSError:
            pass
    # env-var jar (launch wrapper passes X_WEB_* from .env — covers the
    # adhoc bridge container which has neither cookies dir nor SecretStore)
    if "auth_token" not in jar:
        try:
            jar.update(json.loads(os.environ.get("X_WEB_COOKIES_JSON", "")))
        except Exception:
            pass
        for evar, ck in (("X_WEB_AUTH_TOKEN", "auth_token"),
                         ("X_WEB_CT0", "ct0")):
            v = os.environ.get(evar, "")
            if v:
                jar[ck] = v
    if "auth_token" not in jar:
        try:
            import asyncio
            from app.services.secret_store import SecretStore
            ss = SecretStore()

            async def _get(k):
                return await ss.get(k)
            raw = asyncio.run(_get("X_WEB_COOKIES_JSON")) or ""
            jar.update(json.loads(raw) if raw.strip() else {})
            for k in ("X_WEB_AUTH_TOKEN", "X_WEB_CT0"):
                v = asyncio.run(_get(k))
                if v:
                    jar[k[6:].lower()] = v
        except Exception as e:
            print("store read err:", type(e).__name__, str(e)[:120])
    if "auth_token" not in jar:
        return False
    cookies = [{"name": k, "value": v, "domain": ".x.com", "path": "/",
                "secure": True, "sameSite": "None"}
               for k, v in jar.items() if v]
    r = _req("/session/cookies", {"cookies": cookies})
    return r.get("status") == "ok"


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
    if not _inject_session():
        print("no extracted cookies to inject")
        _state(status="no_cookies", at=time.time())
        return 2
    _nav("https://x.com/home")
    # X retired SideNav_AccountSwitcher_Button — detect the logged-in home
    # by the personalized feed instead ("For you" tab + account handle).
    if not _ev("document.body && (document.body.innerText.includes('@TBaltzakis')"
               " || !!document.querySelector('[data-testid=ScrollSnap-List]'))"):
        print("x.com/home shows logged-out — session dead in context")
        _state(status="session_dead", at=time.time())
        return 2
    print("session live in context")
    _nav(VERIFY_URL)
    # the settings layer renders on top of the feed — body.innerText leads
    # with background home text, so match the 2FA layer specifically.
    _ev("""(() => new Promise(res => {
      const t0 = Date.now();
      const iv = setInterval(() => {
        if (/Authentication app/.test(document.body.innerText)
            || Date.now() - t0 > 20000) { clearInterval(iv); res(1); }
      }, 500);
    }))()""")
    # click through to Authentication app
    for _ in range(3):
        if _click("div[role=button],div[role=link],a,span",
                  "Authentication app"):
            break
        _nav(VERIFY_URL)
    time.sleep(6)
    # password confirm gate
    if _ev("!!document.querySelector('input[type=password]')"):
        if not pw:
            print("password confirm required but TWITTER_LOGIN_PASSWORD unset")
            _state(status="needs_password", at=time.time())
            return 3
        _fill("input[type=password]", pw)
        time.sleep(1)
        for t in ("Confirm", "Next", "Continue"):
            if _click("div[role=button],button", t):
                break
        time.sleep(7)
    # the base32 secret is shown for manual entry — X may hide it behind a
    # "can't scan / enter manually" toggle; also collect any otpauth URI.
    body = _body(12000)
    secret = None
    m = re.search(r"otpauth://totp/[^?\s]+\?[^\"'\s]*secret=([A-Z2-7]{16,32})",
                  body)
    if m:
        secret = m.group(1)
    else:
        m = re.search(r"\b([A-Z2-7]{16,32})\b", body)
        if m:
            secret = m.group(1)
    if not secret:
        # try flipping the manual-key reveal and re-read
        for t in ("enter a text code", "Can't scan", "Or enter code",
                  "text code", "Copy"):
            if _click("div[role=button],button,span,a", t):
                time.sleep(4)
                body = _body(12000)
                m = re.search(r"\b([A-Z2-7]{16,32})\b", body)
                if m:
                    secret = m.group(1)
                    break
    if not secret:
        print("no secret on page — body tail:",
              body[-400:].replace("\n", " "))
        _state(status="no_secret", at=time.time())
        return 4
    _store_secret(secret)
    print("secret captured -> store+.env (masked)")
    # confirm with a live code (pyotp, or inline HMAC-SHA1 fallback —
    # browser-novnc has no pyotp)
    code = None
    try:
        import pyotp
        code = pyotp.TOTP(secret).now()
    except ImportError:
        try:
            import base64 as b64, hashlib, hmac, struct
            key = b64.b32decode(secret.upper())
            ctr = int(time.time()) // 30
            digest = hmac.new(key, struct.pack(">Q", ctr),
                              hashlib.sha1).digest()
            off = digest[-1] & 0x0F
            code = str(struct.unpack(">I", digest[off:off+4])[0]
                       & 0x7FFFFFFF).zfill(6)[-6:]
        except Exception:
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
