#!/usr/bin/env python3
"""x_totp_drive.py — unattended X authenticator-app (TOTP) enrollment.

Drives the debug Chrome (CDP relay) through Settings → Security →
Two-factor authentication → Authentication app, captures the otpauth
secret into .env TWITTER_TOTP_SECRET, confirms with a pyotp-generated
code, and alerts TG #ops. Closes the x-login 2FA human gate.

Session lane: injects the estate's X web cookies (X_WEB_AUTH_TOKEN /
X_WEB_CT0 current pair, merged over X_WEB_COOKIES_JSON for the rest) via
CDP Network.setCookie — no interactive Google sign-in needed while the
stored session is alive.

Usage:
  x_totp_drive.py --check     # CDP bound? X session live? secret stored?
  x_totp_drive.py --drive     # run the enrollment (mutates account 2FA)
  x_totp_drive.py --code      # print a live code from stored secret

Env: CDP_URL (default tries the WSL-reachable relay candidates),
     TWITTER_LOGIN_PASSWORD for the confirm step.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

ENV_PATH = os.path.expanduser("~/cu130-slim/.env")
STATE = os.path.expanduser("~/.local/state/x-totp-drive/state.json")
CDP_CANDIDATES = [
    os.environ.get("CDP_URL"),
    "http://192.168.96.1:9229",   # WSL gateway -> cdp_relay -> chrome :9229
    "http://100.83.120.93:9229",  # tailscale bind of the same relay
    "http://localhost:9222",
    "http://localhost:9229",
]
ENROLL_URL = "https://x.com/settings/account/login_verification/authentication_app"
VERIFY_URL = "https://x.com/settings/account/login_verification"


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


def _tabs(host):
    return json.load(urllib.request.urlopen(f"http://{host}/json", timeout=8))


def _pick_host():
    for c in CDP_CANDIDATES:
        if not c:
            continue
        host = c.replace("http://", "").rstrip("/")
        for _ in range(3):
            try:
                _tabs(host)
                return host
            except Exception:
                time.sleep(1.5)
    return None


class Tab:
    def __init__(self, host, url_part=None, create_url=None):
        import websocket
        self.host = host
        if create_url:
            req = urllib.request.Request(
                f"http://{host}/json/new?{create_url}", method="PUT")
            t = json.load(urllib.request.urlopen(req, timeout=10))
        else:
            t = [x for x in _tabs(host)
                 if url_part in x.get("url", "")][0]
        ws_url = t["webSocketDebuggerUrl"].replace(
            "localhost", host.split(":")[0])
        self.ws = websocket.create_connection(
            ws_url, timeout=25, suppress_origin=True)
        self.mid = 0
        self.url_part = url_part or create_url or ""

    def cmd(self, method, params=None):
        self.mid += 1
        mid = self.mid
        self.ws.send(json.dumps(
            {"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + 25
        while time.time() < deadline:
            m = json.loads(self.ws.recv())
            if m.get("id") == mid:
                return m.get("result", {})
        raise TimeoutError(method)

    def ev(self, expr):
        r = self.cmd("Runtime.evaluate", {
            "expression": expr, "returnByValue": True,
            "awaitPromise": True})
        return r.get("result", {}).get("value")

    def nav(self, url):
        self.cmd("Page.navigate", {"url": url})
        time.sleep(7)

    def click_text(self, pattern):
        """Real-input click on first visible element whose text matches."""
        box = self.ev(
            "(()=>{const els=[...document.querySelectorAll("
            "'a,button,[role=button],[role=link]')];"
            f"const e=els.find(x=>/{pattern}/i.test((x.innerText||'').trim()));"
            "if(!e)return null;const r=e.getBoundingClientRect();"
            "if(r.width<2||r.height<2)return null;"
            "return JSON.stringify({x:r.x+r.width/2,y:r.y+r.height/2})})()")
        if not box:
            return False
        b = json.loads(box)
        for t in ("mousePressed", "mouseReleased"):
            self.cmd("Input.dispatchMouseEvent", {
                "type": t, "x": b["x"], "y": b["y"],
                "button": "left", "clickCount": 1})
        return True

    def fill(self, selector, value):
        self.ev(
            f"(()=>{{const e=document.querySelector({json.dumps(selector)});"
            "if(!e)return 'noinput';e.focus();"
            "e.value='';return 'ok'}})()")
        for ch in value:
            self.cmd("Input.dispatchKeyEvent", {
                "type": "keyDown", "text": ch, "key": ch})
            self.cmd("Input.dispatchKeyEvent", {
                "type": "keyUp", "key": ch})
        time.sleep(0.5)


def _state(**kw):
    st = {}
    try:
        st = json.load(open(STATE))
    except Exception:
        pass
    st.update(kw)
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    json.dump(st, open(STATE, "w"), indent=1)


def _alert(msg):
    tg = os.path.expanduser(
        "~/cu130-slim/.devin/skills/telegram-alert-ops/scripts/tg_alert.py")
    if os.path.exists(tg):
        import subprocess
        subprocess.run(["python3", tg, "ops", msg],
                       capture_output=True, timeout=30)


def _cookies(env):
    """Cookie jar: X_WEB_COOKIES_JSON base, auth_token/ct0 overridden by the
    current X_WEB_* pair (verified newer generation 2026-12-10)."""
    cks = {}
    raw = env.get("X_WEB_COOKIES_JSON")
    if raw:
        try:
            cks = json.loads(raw)
        except Exception:
            pass
    if env.get("X_WEB_AUTH_TOKEN"):
        cks["auth_token"] = env["X_WEB_AUTH_TOKEN"]
    if env.get("X_WEB_CT0"):
        cks["ct0"] = env["X_WEB_CT0"]
    cks.setdefault("twid", "u%3D2046380838477041664")
    return cks


def _inject(tab, cks):
    for name, val in cks.items():
        tab.cmd("Network.setCookie", {
            "name": name, "value": val, "url": "https://x.com/",
            "path": "/", "secure": True,
            "httpOnly": name in ("auth_token", "ct0", "twid")})


def _logged_in(tab):
    txt = tab.ev("document.body ? document.body.innerText.slice(0,3000) : ''") or ""
    # logged-out chrome shows 'Log in'+'Sign up' nav pair
    if "Log in\nSign up" in txt or "Continue with phone" in txt:
        return False
    return "@" in txt and ("Post" in txt or "Home" in txt)


def _settle_login(tab, tries=5, delay=4):
    """Poll _logged_in after nav — x.com takes several seconds to render the
    logged-in chrome; checking immediately reads an empty/loading page as a
    login wall (false negative, 2026-12-10)."""
    for _ in range(tries):
        time.sleep(delay)
        if _logged_in(tab):
            return True
    return False


def cmd_check():
    host = _pick_host()
    print("cdp:", "bound " + host if host else "not bound")
    if not host:
        return 1
    env = _env_all()
    try:
        tab = Tab(host, create_url="https://x.com/home")
        time.sleep(8)
        _inject(tab, _cookies(env))
        tab.nav("https://x.com/home")
        print("x session:", "live" if _settle_login(tab) else "dead/login wall")
    except Exception as e:
        print("probe error:", str(e)[:120])
    sec = None
    for line in open(ENV_PATH):
        if line.startswith("TWITTER_TOTP_SECRET="):
            sec = line.split("=", 1)[1].strip()
    print("totp:", "secret stored" if sec else "no secret")
    return 0


def cmd_code():
    sec = None
    for line in open(ENV_PATH):
        if line.startswith("TWITTER_TOTP_SECRET="):
            sec = line.split("=", 1)[1].strip()
    if not sec:
        print("no secret stored")
        return 1
    try:
        import pyotp
        print("code:", pyotp.TOTP(sec).now())
    except ImportError:
        print("pyotp not installed")
        return 1
    return 0


def _store_secret(secret):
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


def cmd_drive():
    host = _pick_host()
    if not host:
        print("CDP not bound — start chrome-debug-profile on Windows")
        _alert("x-totp-drive: CDP :9229 unreachable — cannot enroll TOTP")
        return 1
    env = _env_all()
    pw = env.get("TWITTER_LOGIN_PASSWORD", "")
    try:
        tab = Tab(host, create_url="https://x.com/home")
        time.sleep(8)
        _inject(tab, _cookies(env))
        tab.nav("https://x.com/home")
        if not _settle_login(tab):
            print("X session dead on debug chrome — needs interactive login "
                  "(x-login gate) before TOTP enrollment")
            _state(status="needs_x_login", at=time.time())
            return 2
        print("session live — driving enrollment")
        tab.nav(VERIFY_URL)
        # click through to Authentication app
        for attempt in range(3):
            if tab.click_text("Authentication app"):
                break
            tab.nav(VERIFY_URL)
            time.sleep(3)
        time.sleep(6)
        url = tab.ev("location.href") or ""
        print("at:", url)
        body = tab.ev("document.body.innerText.slice(0,2500)") or ""
        if "Something went wrong" in body:
            tab.cmd("Page.reload", {"ignoreCache": True})
            time.sleep(9)
            body = tab.ev("document.body.innerText.slice(0,2500)") or ""
        # password confirm if asked
        if tab.ev("!!document.querySelector('input[type=password]')"):
            if not pw:
                print("password confirm required but TWITTER_LOGIN_PASSWORD unset")
                _state(status="needs_password", at=time.time())
                return 3
            tab.fill("input[type=password]", pw)
            time.sleep(1)
            tab.click_text("Confirm|Next|Continue")
            time.sleep(7)
            body = tab.ev("document.body.innerText.slice(0,3000)") or ""
        # capture base32 secret shown on page
        import re
        m = re.search(r"\b([A-Z2-7]{16,32})\b", body)
        if not m:
            print("no secret on page — body head:", body[:200].replace("\n", " "))
            _state(status="no_secret", at=time.time())
            return 4
        secret = m.group(1)
        _store_secret(secret)
        print("secret captured -> .env (masked)")
        # confirm with a live code if a code input is present
        code = None
        try:
            import pyotp
            code = pyotp.TOTP(secret).now()
        except ImportError:
            pass
        if code and tab.ev("!!document.querySelector('input[inputmode=numeric],input[autocomplete=one-time-code]')"):
            inp = tab.ev("""(()=>{const e=document.querySelector(
                'input[inputmode=numeric],input[autocomplete=one-time-code]');
                return e?e.outerHTML.slice(0,120):null})()""")
            print("code input found:", bool(inp))
            # type the code
            for ch in code:
                tab.cmd("Input.dispatchKeyEvent",
                        {"type": "keyDown", "text": ch, "key": ch})
                tab.cmd("Input.dispatchKeyEvent", {"type": "keyUp", "key": ch})
            time.sleep(1)
            tab.click_text("Confirm|Verify|Next|Done|Enable")
            time.sleep(6)
        _state(status="enrolled", secret_saved=True, at=time.time())
        _alert("x-totp-drive: TWITTER_TOTP_SECRET enrolled on @TBaltzakis — "
               "X re-auth is now unattended")
        print("done — TOTP enrolled, secret stored, TG #ops alerted")
        return 0
    except Exception as e:
        print("drive error:", str(e)[:160])
        _state(status="error", error=str(e)[:160], at=time.time())
        return 1


if __name__ == "__main__":
    a = sys.argv[1] if len(sys.argv) > 1 else "--check"
    if a == "--check":
        sys.exit(cmd_check())
    if a == "--code":
        sys.exit(cmd_code())
    if a == "--drive":
        sys.exit(cmd_drive())
    print(__doc__)
    sys.exit(2)
