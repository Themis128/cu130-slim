#!/usr/bin/env python3
"""ig_session_heal.py — restore a logged-in instagram.com session on the
shared browser bridge WITHOUT touching the DOM login form.

Chain (researched 2026-12-03 — vana-com/data-connectors PR #61,
instaloader cookie contract):
  1. API-login: GET instagram.com (mints csrftoken) → POST
     /api/v1/web/accounts/login/ajax/ with enc_password in IG's own wire
     format `#PWD_INSTAGRAM_BROWSER:0:<unix_ts>:<password>` — no DOM,
     no Bloks, no React, no isTrusted problems.
  2. Inject sessionid+csrftoken+ds_user_id+rur into the bridge browser
     via /session/cookies.
  3. threads-sso: wipe threads cookies, load threads.com/login, extract
     the embedded oidc_url, navigate it, click the profile card →
     threads.com session — password-free.

Run inside social-api (needs secret store + bridge):

    ig_session_heal.py seed [--user t_baltzakis]   # steps 1-2 + verify
    ig_session_heal.py threads-sso [--profile t_baltzakis]  # step 3
    ig_session_heal.py full        # both, then print verification

Exit 0 on success, 3 on human-gate (checkpoint/2FA without secret).
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, "/app")

BRIDGE = os.environ.get("BROWSER_BRIDGE_URL", "http://browser-novnc:9223")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# In-container the bridge is the engagement-browser service; browser-novnc
# is the same role on some topologies — try both.
BRIDGES = ["http://engagement-browser:9223", "http://browser-novnc:9223", "http://localhost:9223", "http://127.0.0.1:9223"]


def bridge_base() -> str:
    for b in BRIDGES:
        try:
            urllib.request.urlopen(b + "/health", timeout=4)
            return b
        except Exception:
            continue
    return BRIDGE


def bridge(ep: str, payload: dict | None = None, method: str = "POST") -> dict:
    base = bridge_base()
    if payload is not None:
        payload = {"platform": "instagram", **payload}
    r = urllib.request.Request(
        base + ep,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json", "X-Platform": "instagram"},
        method=method)
    try:
        with urllib.request.urlopen(r, timeout=30) as f:
            return json.loads(f.read())
    except urllib.error.HTTPError as e:
        return {"error": f"{e.code} {e.read()[:200]}"}
    except Exception as e:
        return {"error": str(e)}


def ensure_session() -> None:
    """The bridge browser dies across restarts/contention — start one if idle."""
    try:
        st = json.loads(urllib.request.urlopen(bridge_base() + "/session/status", timeout=6).read())
    except Exception:
        st = {}
    if not st or st.get("status") in (None, "idle", "error", "stopped"):
        bridge("/session/stop", {})
        bridge("/session/start", {"platform": "instagram"})
        time.sleep(5)


class IgApi:
    """Minimal web login client — mirrors what instagram.com's own JS does."""

    def __init__(self) -> None:
        import http.cookiejar
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))

    def _req(self, url: str, data: bytes | None = None, headers: dict | None = None):
        h = {"User-Agent": UA, "X-Requested-With": "XMLHttpRequest"}
        h.update(headers or {})
        r = urllib.request.Request(url, data=data, headers=h)
        try:
            return self.opener.open(r, timeout=20)
        except urllib.error.HTTPError as e:
            return e

    def cookie(self, name: str) -> str | None:
        for c in self.jar:
            if c.name == name:
                return c.value
        return None

    def login(self, user: str, password: str) -> dict:
        # 1. csrftoken bootstrap
        self._req("https://www.instagram.com/accounts/login/")
        csrf = self.cookie("csrftoken")
        if not csrf:
            return {"status": "error", "message": "no csrftoken"}
        # 2. ajax login — enc_password v0 wire format
        enc = f"#PWD_INSTAGRAM_BROWSER:0:{int(time.time())}:{password}"
        body = urllib.parse.urlencode({
            "username": user, "enc_password": enc,
            "optIntoOneTap": "false", "queryParams": "{}", "stopDeletionNonce": "",
            "trustedDeviceRecords": "{}"}).encode()
        r = self._req(
            "https://www.instagram.com/api/v1/web/accounts/login/ajax/",
            data=body,
            headers={
                "X-CSRFToken": csrf,
                "X-IG-App-ID": "936619743392459",
                "X-Instagram-AJAX": "1",
                "Referer": "https://www.instagram.com/accounts/login/",
                "Content-Type": "application/x-www-form-urlencoded",
            })
        try:
            payload = json.loads(r.read())
        except Exception:
            return {"status": "error", "message": f"non-json response {getattr(r, 'code', '?')}"}
        if payload.get("authenticated"):
            return {"status": "ok"}
        if payload.get("two_factor_required"):
            return {"status": "two_factor", "identifier": payload.get("two_factor_info", {}).get("two_factor_identifier")}
        if payload.get("checkpoint_url"):
            return {"status": "checkpoint", "url": payload["checkpoint_url"]}
        return {"status": "error", "message": (payload.get("message") or json.dumps(payload))[:200]}

    def session_cookies(self) -> list[dict]:
        out = []
        for name in ("sessionid", "csrftoken", "ds_user_id", "rur", "mid", "ig_did"):
            v = self.cookie(name)
            if v:
                out.append({"name": name, "value": v, "domain": ".instagram.com",
                            "path": "/", "secure": True, "httpOnly": name == "sessionid"})
        return out


def profile_totp_keys(user: str) -> list[str]:
    """Secret-store TOTP keys in preference order for an IG username.

    Per-profile seeds win first: enrollments are per-IG-account in Accounts
    Center (verified 2026-12-10/11 — same Meta Account yields DIFFERENT
    authenticators per profile), so ``t_baltzakis`` maps to
    ``INSTAGRAM_TOTP_SECRET_T_BALTZAKIS`` and never shares cloudless.gr's
    seed. ``INSTAGRAM_TOTP_SECRET`` is the cloudless.gr-global enrollment;
    ``META_TOTP_SECRET`` is the FB-side last resort Meta usually rejects
    for Instagram. Key names only — never print values.
    """
    suffix = re.sub(r"[^A-Z0-9]+", "_", user.upper()).strip("_")
    keys = [f"INSTAGRAM_TOTP_SECRET_{suffix}"] if suffix else []
    return keys + ["INSTAGRAM_TOTP_SECRET", "META_TOTP_SECRET"]


def seed(user: str) -> int:
    """In-browser login: the POST runs INSIDE the bridge Chrome so IG's
    integrity system sees a real-browser fingerprint. urllib/API clients
    get `FakeIncorrectPassword` even with the correct password (integrity
    heuristic — confirmed by ex-Meta writeup + brave/brave-browser#42993).
    """
    import asyncio

    from app.services.secret_store import secret_store
    pw = asyncio.run(secret_store.get("META_ACCOUNT_PASSWORD")) or asyncio.run(secret_store.get("INSTAGRAM_PASSWORD"))
    if not pw:
        print("no Meta/IG password in secret store", file=sys.stderr)
        return 3

    ensure_session()
    # parked on the login page — same-origin fetch from here carries the
    # browser's real cookies (datr/mid/ig_did) and TLS fingerprint.
    bridge("/session/navigate", {"url": "https://www.instagram.com/accounts/login/"})
    time.sleep(6)
    enc = f"#PWD_INSTAGRAM_BROWSER:0:{int(time.time())}:{pw}"
    js = """(async () => {
      const csrf = (document.cookie.match(/csrftoken=([^;]+)/) || [])[1] || '';
      const body = new URLSearchParams({
        username: %s, enc_password: %s, optIntoOneTap: 'false',
        queryParams: '{}', stopDeletionNonce: '', trustedDeviceRecords: '{}'});
      const r = await fetch('/api/v1/web/accounts/login/ajax/', {
        method: 'POST', credentials: 'include',
        headers: {'X-CSRFToken': csrf, 'X-IG-App-ID': '936619743392459',
                  'X-Instagram-AJAX': '1', 'X-Requested-With': 'XMLHttpRequest',
                  'Content-Type': 'application/x-www-form-urlencoded'},
        body: body.toString()});
      const t = await r.text();
      let d = {}; try { d = JSON.parse(t); } catch (e) {}
      const tfi = d.two_factor_info || {};
      return JSON.stringify({code: r.status, authenticated: !!d.authenticated,
        two_factor_required: !!d.two_factor_required,
        two_factor_identifier: tfi.two_factor_identifier || '',
        error_type: d.error_type || '', message: (d.message || '').slice(0, 150)});
    })()""" % (json.dumps(user), json.dumps(enc))
    rr = bridge("/session/evaluate", {"expression": js})
    print("login response:", (rr.get("result") or rr.get("error") or "?")[:600])
    try:
        res = json.loads(rr.get("result", "{}"))
    except Exception:
        res = {}
    if res.get("two_factor_required") and not res.get("authenticated"):
        # TOTP lane — per-profile IG-scoped seed first (enrollments are
        # per-IG-account in Accounts Center; t_baltzakis verified
        # 2026-12-11), then the cloudless.gr-global INSTAGRAM_TOTP_SECRET,
        # then META_TOTP_SECRET as the FB-side last resort Meta usually
        # rejects for Instagram.
        ident = res.get("two_factor_identifier") or ""
        totp_secret = None
        totp_key_used = None
        for key in profile_totp_keys(user):
            totp_secret = asyncio.run(secret_store.get(key))
            if totp_secret:
                totp_key_used = key
                break
        if not (ident and totp_secret):
            print("two_factor_required but no identifier/TOTP secret — human gate")
            return 3
        import pyotp
        code = pyotp.TOTP(totp_secret.replace(" ", "")).now()
        print(f"totp: minted code from secret-store key {totp_key_used} (value never printed)")
        js2 = """(async () => {
          const csrf = (document.cookie.match(/csrftoken=([^;]+)/) || [])[1] || '';
          const body = new URLSearchParams({
            username: %s, verificationCode: %s, identifier: %s,
            verification_method: '6', queryParams: '{}'});
          const r = await fetch('/api/v1/web/accounts/login/ajax/two_factor/', {
            method: 'POST', credentials: 'include',
            headers: {'X-CSRFToken': csrf, 'X-IG-App-ID': '936619743392459',
                      'X-Instagram-AJAX': '1', 'X-Requested-With': 'XMLHttpRequest',
                      'Content-Type': 'application/x-www-form-urlencoded'},
            body: body.toString()});
          const t = await r.text();
          let d = {}; try { d = JSON.parse(t); } catch (e) {}
          return JSON.stringify({code: r.status, authenticated: !!d.authenticated,
            error_type: d.error_type || '', message: (d.message || t).slice(0, 200)});
        })()""" % (json.dumps(user), json.dumps(code), json.dumps(ident))
        rr = bridge("/session/evaluate", {"expression": js2})
        print("2fa response:", (rr.get("result") or rr.get("error") or "?")[:250])
        try:
            res = json.loads(rr.get("result", "{}"))
        except Exception:
            res = {}
    if not res.get("authenticated"):
        print("login incomplete:", json.dumps(res)[:200] or "unparseable response")
        return 3

    # verify — cookies landed in the browser itself
    bridge("/session/navigate", {"url": "https://www.instagram.com/"})
    time.sleep(6)
    rr = bridge("/session/evaluate", {"expression":
        "JSON.stringify({url:location.href.slice(0,60),sid:document.cookie.includes('sessionid'),loggedIn:!!document.querySelector('a[href*=\"/direct/\"],svg[aria-label=\"Home\"]')})"})
    try:
        state = json.loads(rr.get("result", "{}"))
    except Exception:
        state = {}
    print("verify:", state)
    return 0 if (state.get("loggedIn") or state.get("sid")) else 3


def transplant(host: str, port: int) -> int:
    """Copy the live instagram.com session from a CDP-reachable browser
    (the user's debug Chrome on the Windows host — :9229) into the bridge.
    No password, no 2FA: the session already exists. Chrome >=136 encrypts
    cookie values app-bound, but Network.getCookies over CDP returns
    PLAINTEXT values — the browser decrypts for us."""
    import websocket
    ver = json.loads(urllib.request.urlopen(f"http://{host}:{port}/json/version", timeout=6).read())
    ws = websocket.create_connection(ver["webSocketDebuggerUrl"], timeout=15)
    ws.send(json.dumps({"id": 1, "method": "Storage.getCookies", "params": {}}))
    cookies = []
    while True:
        msg = json.loads(ws.recv())
        if msg.get("id") == 1:
            cookies = (msg.get("result") or {}).get("cookies", [])
            break
    ws.close()
    ig = [c for c in cookies if "instagram.com" in (c.get("domain") or "")]
    if not any(c["name"] == "sessionid" and c.get("value") for c in ig):
        print("no live sessionid on the CDP browser — transplant impossible")
        return 3
    inj = [{
        "name": c["name"], "value": c["value"], "domain": c["domain"],
        "path": c.get("path", "/"), "secure": c.get("secure", True),
        "httpOnly": c.get("httpOnly", False),
    } for c in ig if c["name"] in ("sessionid", "csrftoken", "ds_user_id", "rur", "mid", "ig_did", "datr")]
    r = bridge("/session/cookies", {"cookies": inj})
    print("injected", len(inj), "cookies:", r if r.get("error") else "ok")
    bridge("/session/navigate", {"url": "https://www.instagram.com/"})
    time.sleep(7)
    # saved-profile interstitial: IG recognizes the session but parks on
    # "Continue" — the click must be trusted (Playwright mouse), and the
    # post-click redirect (instagram.com/?... or one_tap_app_login) is what
    # the bridge watcher needs to see before its login-detect deadline.
    rr = bridge("/session/evaluate", {"expression": """JSON.stringify(
      [...document.querySelectorAll('div[role=button],button')].map(b=>{
        const r=b.getBoundingClientRect();
        return {t:(b.innerText||'').trim().slice(0,30), x:Math.round(r.x+r.width/2), y:Math.round(r.y+r.height/2), vis:r.width>0&&r.height>0}
      }).filter(b=>b.vis && b.t==='Continue'))"""})
    try:
        btns = json.loads(rr.get("result", "[]"))
    except Exception:
        btns = []
    if btns:
        r = bridge("/session/mouse-click", {"x": btns[0]["x"], "y": btns[0]["y"]})
        print("continue click:", "ok" if r.get("clicked") else str(r)[:80])
        time.sleep(8)
    rr = bridge("/session/evaluate", {"expression":
        "JSON.stringify({url:location.href.slice(0,70),loggedIn:!!document.querySelector('a[href*=\"/direct/\"],svg[aria-label=\"Home\"]')})"})
    try:
        state = json.loads(rr.get("result", "{}"))
    except Exception:
        state = {}
    print("verify:", state)
    ok = state.get("loggedIn") or "instagram.com/?" in str(state.get("url", ""))
    return 0 if ok else 3


def threads_sso(profile: str) -> int:
    """Drive threads.com login via the IG-backed SSO. Flow as verified live
    2026-12-03 (the embedded `"oidc_url"` in the login-page HTML is GONE —
    the current page builds the SSO redirect behind buttons):
      threads.com/login → click "Use your Instagram account"
        → click "Continue with Instagram"
        → instagram.com picker → click "Continue" (needs device-trust
          re-auth if the browser isn't trusted — the session transplant
          alone does NOT clear that UI gate; SSO completion depends on it).
    Returns 0 when threads.com lands logged in."""
    ensure_session()

    def evaljs(expr):
        rr = bridge("/session/evaluate", {"expression": expr})
        return rr.get("result") or ""

    def click_text(want):
        btns_raw = evaljs("""JSON.stringify(
          [...document.querySelectorAll('div[role=button],button')].map(b=>{
            const r=b.getBoundingClientRect();
            return {t:(b.innerText||'').trim().slice(0,40), x:Math.round(r.x+r.width/2), y:Math.round(r.y+r.height/2), vis:r.width>0&&r.height>0}
          }).filter(b=>b.vis && b.t))""")
        try:
            btns = json.loads(btns_raw)
        except Exception:
            return False
        target = next((b for b in btns if want in b["t"]), None)
        if not target:
            return False
        r = bridge("/session/mouse-click", {"x": target["x"], "y": target["y"]})
        return bool(r.get("clicked"))

    bridge("/session/navigate", {"url": "https://www.threads.com/login/"})
    time.sleep(6)
    state = evaljs("JSON.stringify({url:location.href.slice(0,80)})")
    if "threads.com/login" not in state:
        print("already past login —", state)
        return 0
    for step, want in (("use-ig", "Use your Instagram account"),
                       ("continue-ig", "Continue with Instagram"),
                       ("picker", "Continue")):
        if not click_text(want):
            print(f"step {step}: button '{want}' not found")
            if step != "picker":
                return 3
            break
        time.sleep(8)
    state = evaljs("""JSON.stringify({url:location.href.slice(0,90),
      body:(document.body.innerText||'').slice(0,120)})""")
    print("final state:", state[:220])
    try:
        url = json.loads(state).get("url", "")
    except Exception:
        url = ""
    ok = "threads.com" in url and "login" not in url
    return 0 if ok else 3


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["seed", "threads-sso", "full", "transplant"])
    ap.add_argument("--cdp-host", default="192.168.96.1")
    ap.add_argument("--cdp-port", type=int, default=9229)
    ap.add_argument("--user", default="t_baltzakis")
    ap.add_argument("--profile", default="t_baltzakis")
    args = ap.parse_args()
    if args.cmd == "transplant":
        ensure_session()
        return transplant(args.cdp_host, args.cdp_port)
    if args.cmd == "seed":
        return seed(args.user)
    if args.cmd == "threads-sso":
        return threads_sso(args.profile)
    rc = seed(args.user)
    if rc == 0:
        return threads_sso(args.profile)
    return rc


if __name__ == "__main__":
    sys.exit(main())
