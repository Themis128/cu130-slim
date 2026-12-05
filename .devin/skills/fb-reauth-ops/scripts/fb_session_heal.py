#!/usr/bin/env python3
"""fb_session_heal.py — keep the :9229 debug-Chrome facebook.com session
alive so the OAuth-consent and Meta-Business lanes (fb_reauth,
meta_billing_watch, meta_payment_helper) never block on a manual login.

Same shape as li_session_heal.py but for Facebook:

  status   probe logged-in state + stored-cookie freshness (read-only)
  capture  (re)store the live facebook.com cookie set -> state dir (0600)
  heal     if logged out: inject stored cookies (c_user+xs) -> verify;
           else credential login via FB_LOGIN_ID (phone; falls back to
           FACEBOOK_USERNAME)/FACEBOOK_PASSWORD
           -> click through save-device/checkpoint buttons -> on 2FA pull
           the SMS code off the phone (phone-2fa-ops fb_code.py) and
           submit -> verify. Alerts TG #ops on human-needed (deduped).

CDP machinery is reused from li_session_heal (dedicated /json/new tab +
background-reader websocket — never hijacks existing tabs).

Auth cookies: c_user + xs are the critical pair; the full set is stored.
State: ~/.local/state/fb-debug-session/  (outside the repo — never commit)
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]
                     / "linkedin-portal-gates-ops" / "scripts"))
from li_session_heal import (CDP, _cdp_base, _close_tab,  # noqa: E402

                             _env)

# WSL host IP — the Windows gateway moves subnets on vSwitch rebuilds
# (172.22.144.1 -> 192.168.96.1 observed 2026-11-18). Resolve live.
try:
    WSL_HOST_IP = os.environ.get("WSL_HOST_IP") or subprocess.run(
        ["sh", "-c", "ip route | awk '/default/ {print $3; exit}'"],
        capture_output=True, text=True, timeout=5).stdout.strip() \
        or "172.22.144.1"
except Exception:
    WSL_HOST_IP = "172.22.144.1"

REPO = Path(__file__).resolve().parents[4]
STATE_DIR = Path.home() / ".local/state/fb-debug-session"
COOKIE_FILE = STATE_DIR / "cookies.json"
STATE_FILE = STATE_DIR / "heal-state.json"
TG_ALERT = REPO / ".devin/skills/telegram-alert-ops/scripts/tg_alert.py"
FB_CODE = REPO / ".devin/skills/phone-2fa-ops/scripts/fb_code.py"

PROBE_URL = "https://www.facebook.com/"
LOGIN_URL = "https://www.facebook.com/login/"

EVAL_STATE = r"""
(() => {
  const url = location.href;
  const hasLoginForm = !!document.querySelector(
    '#email, input[name="email"], input[name="pass"]');
  const loggedIn = !!document.querySelector(
    '[aria-label="Your profile"], [aria-label="Account Controls"], '
    + 'div[role="navigation"] a[href*="/me"], '
    + '#feed_columns, [data-pagelet*="Feed"]') && !hasLoginForm;
  const checkpoint = /checkpoint|two_factor|approvals|login\.php|login\//
    .test(url);
  const captcha = !!document.querySelector(
    'iframe[src*="captcha"], #captcha, [class*="captcha"]');
  // generic checkpoint-ish headings FB shows mid-flow
  const body = (document.body ? document.body.innerText : '').slice(0, 400);
  const needCode = /enter the code|confirmation code|approvals code|two.factor/i.test(body);
  return JSON.stringify({url, loggedIn, hasLoginForm, checkpoint,
    captcha, needCode, title: document.title});
})()
"""

CHECKPOINT_RE = re.compile(
    r"checkpoint|two_factor|approvals|login\.php|login/")

# Fill + submit the classic login form (React-controlled inputs need the
# native setter + input events).
EVAL_LOGIN = r"""
(() => {
  const user = %s, pass = %s;
  const set = (el, v) => {
    const setter = Object.getOwnPropertyDescriptor(
      window.HTMLInputElement.prototype, 'value').set;
    setter.call(el, v);
    el.dispatchEvent(new Event('input', {bubbles:true}));
    el.dispatchEvent(new Event('change', {bubbles:true}));
  };
  const e = document.querySelector('#email, input[name="email"]');
  const p = document.querySelector('#pass, input[name="pass"]');
  if (!e || !p) return 'no-form';
  set(e, user); set(p, pass);
  const b = document.querySelector('#loginbutton, button[name="login"], '
    + 'button[type="submit"]');
  if (b) b.click(); else if (e.form) e.form.submit();
  return 'submitted';
})()
"""

# Post-login interstitials — save-login / "This was me" / continue.
# Never clicks deny/cancel/not-you.
EVAL_CLICKTHROUGH = r"""
(() => {
  if (!/checkpoint|login|approvals/.test(location.href)) return 'skip';
  const els = [...document.querySelectorAll(
    'button,[role=button],input[type=submit],a[role=link]')];
  const b = els.find(e => /this was me|save|continue|not now|got it|ok$/i
    .test((e.innerText||e.value||e.getAttribute('aria-label')||'').trim())
    && (e.innerText||e.value||'').trim().length < 60
    && !/cancel|deny|not you|log out|decline/i.test(e.innerText||''));
  if (b) { b.click(); return 'clicked:' + (b.innerText||b.value||'')
    .trim().slice(0,40); }
  return 'no-button';
})()
"""

# On checkpoint "choose a way to confirm" screens prefer the
# authenticator-app method now that META_TOTP_SECRET is enrolled.
EVAL_PICK_METHOD = r"""
(() => {
  const els = [...document.querySelectorAll(
    '[role=button],button,a,label,div[tabindex]')];
  const b = els.find(e => /authentication app|authenticator app|"
    + "google authenticator|duo mobile/i.test(e.innerText||''));
  if (b) { b.click(); return 'picked-app'; }
  return 'no-method-choice';
})()
"""

EVAL_2FA = r"""
(() => {
  const code = %s;
  const inp = document.querySelector(
    'input[name="approvals_code"], input[name="code"], '
    + 'input[type="tel"], input[autocomplete="one-time-code"], '
    + 'input[name="verification_code"]');
  if (!inp) return 'no-code-field';
  const setter = Object.getOwnPropertyDescriptor(
    window.HTMLInputElement.prototype, 'value').set;
  setter.call(inp, code);
  inp.dispatchEvent(new Event('input', {bubbles:true}));
  inp.dispatchEvent(new Event('change', {bubbles:true}));
  const b = [...document.querySelectorAll(
    'button,[role=button],input[type=submit]')].find(e =>
    /continue|submit|confirm|next|log in/i.test(
      (e.innerText||e.value||'').trim()));
  if (b) b.click();
  return 'code-submitted';
})()
"""

# FB's current login is a two-step gate, not the classic form:
#   1) saved-profile chooser ("Themistoklis Baltzakis — Continue")
#   2) "Log into your Meta Account" password dialog (pass only, no email)
# JS .click() does not advance the chooser — it needs a real mouse event.
EVAL_GATE_PROBE = r"""
JSON.stringify({
  e: !!document.querySelector('#email,input[name="email"]'),
  p: !!document.querySelector('#pass,input[name="pass"]'),
  card: document.body &&
    document.body.innerText.includes("another profile"),
  u: location.href.slice(0, 90)
})
"""

# Fill the password-only Meta Account dialog (account preselected).
EVAL_FILL_PASS_ONLY = r"""
(() => {
  const pw = %s;
  const p = document.querySelector('#pass,input[name="pass"]');
  if (!p) return 'no-pass';
  const setter = Object.getOwnPropertyDescriptor(
    window.HTMLInputElement.prototype, 'value').set;
  setter.call(p, pw);
  p.dispatchEvent(new Event('input', {bubbles:true}));
  p.dispatchEvent(new Event('change', {bubbles:true}));
  return 'filled:' + p.value.length;
})()
"""

# Bounding box of a visible button/div[role=button] with exact text —
# for Input.dispatchMouseEvent real clicks.
EVAL_BUTTON_BOX = r"""
(() => {
  const want = %s;
  const b = [...document.querySelectorAll(
    'div[role=button],button,a')].find(e => e.offsetParent
    && (e.innerText || '').trim() === want);
  if (!b) return null;
  const r = b.getBoundingClientRect();
  return JSON.stringify({x: r.x + r.width / 2, y: r.y + r.height / 2});
})()
"""


def _state():
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def _save_state(s):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(s, indent=1))


def _load_cookies():
    try:
        return json.loads(COOKIE_FILE.read_text())
    except Exception:
        return []


def _save_cookies(cookies):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    COOKIE_FILE.write_text(json.dumps(cookies, indent=1))
    os.chmod(COOKIE_FILE, 0o600)


def _alert(text):
    if TG_ALERT.exists():
        subprocess.run([sys.executable, str(TG_ALERT), "P2", text],
                       capture_output=True, timeout=30)


def _fb_sms_code():
    """Newest Facebook 2FA SMS code off the phone, or None."""
    if not FB_CODE.exists():
        return None
    try:
        r = subprocess.run([sys.executable, str(FB_CODE), "--latest"],
                           capture_output=True, text=True, timeout=60)
        for tok in (r.stdout or "").split():
            if tok.isdigit() and 4 <= len(tok) <= 8:
                return tok
    except Exception:
        pass
    return None


def _fb_totp_code():
    """Current TOTP from META_TOTP_SECRET (authenticator app enrolled
    2026-11-15), or None when unset/unavailable."""
    secret = (_env("META_TOTP_SECRET") or "").strip()
    if not secret:
        return None
    try:
        import pyotp
        return pyotp.TOTP(secret).now()
    except Exception:
        return None


def _find_fb_tab(base):
    """Existing facebook.com page target — fresh /json/new tabs to FB take
    ~60-90s before CDP evals respond (heavy renderer boot on a RAM-tight
    host), while already-loaded FB tabs answer instantly. Reuse one."""
    try:
        tabs = json.loads(urllib.request.urlopen(
            base + "/json", timeout=8).read())
    except Exception:
        return None
    for t in tabs:
        if (t.get("type") == "page"
                and "facebook.com" in (t.get("url") or "")):
            return t
    return None


def _eval_quick(c, expr, timeout=20):
    """Runtime.evaluate with a short fuse — FB tabs can wedge evals for
    ~45s during renderer boot; probe loops must not stall on that."""
    r = c.cmd("Runtime.evaluate", {
        "expression": expr, "returnByValue": True,
        "awaitPromise": True}, timeout=timeout)
    return r.get("result", {}).get("value")


def _activate_tab(base, target_id):
    """Wake a Memory-Saver-frozen/discarded background tab — page-session
    CDP commands (Runtime.evaluate, Network.*) time out on frozen targets
    until Target.activateTarget unfreezes them. Browser-level ws."""
    try:
        ver = json.loads(urllib.request.urlopen(
            base + "/json/version", timeout=8).read())
        ws_url = ver.get("webSocketDebuggerUrl")
        if not ws_url:
            return
        c = CDP(ws_url)
        try:
            c.cmd("Target.activateTarget", {"targetId": target_id},
                  timeout=10)
        finally:
            c.close()
    except Exception:
        pass


def _wait_eval_live(c, tries=18, wake=None):
    """Poll until the tab answers evals (FB renderer boot can take a
    while); returns True once responsive. `wake` (optional) re-runs
    between tries to unfreeze a Memory-Saver'd tab."""
    for i in range(tries):
        if _eval_quick(c, "1", timeout=12) is not None:
            return True
        if wake and i:
            wake()
        time.sleep(5)
    return False


def _wait_cmd_live(c, tries=6):
    """Browser-level liveness — Storage.getCookies is served by the
    browser process and answers even while the tab's renderer main
    thread is stalled (the feed blocks evals for 80s+ under host RAM
    pressure). The old eval-'1' check misread those stalls as dead tabs
    and triggered destructive tab replaces / false logout verdicts."""
    for _ in range(tries):
        r = c.cmd("Storage.getCookies", {}, timeout=8)
        if "_error" not in r:
            return True
        time.sleep(2)
    return False


def _tab_url(base, tab_id):
    """Target URL from /json — browser-level, always fresh even when the
    renderer is stalled."""
    if not tab_id:
        return ""
    try:
        tabs = json.loads(urllib.request.urlopen(
            base + "/json", timeout=8).read())
        for t in tabs:
            if t.get("id") == tab_id:
                return t.get("url") or ""
    except Exception:
        pass
    return ""


def _open_fb_tab(base, url):
    req = urllib.request.Request(
        base + "/json/new?" + urllib.parse.quote(url, safe=""),
        method="PUT")
    return json.loads(urllib.request.urlopen(req, timeout=15).read())


def with_fb_tab(base, fn, settle_url=None):
    """Attach to an existing facebook.com tab (navigating it to
    settle_url if given), else open a fresh one. A wedged attached tab
    (evals never respond — happens to FB tabs spawned during RAM
    pressure) is closed and replaced with a fresh one. Always closes
    only tabs it created or proved dead."""
    url = settle_url or PROBE_URL
    tab = _find_fb_tab(base)
    created = False
    if tab is not None:
        try:
            c = CDP(tab["webSocketDebuggerUrl"])
        except Exception as e:
            # /json can list a target that already died — "No such target
            # id" on handshake. Treat it like a wedged tab.
            print(f"stale FB tab target ({e}) — replacing", flush=True)
            _close_tab(base, tab.get("id", ""))
            tab = None
    if tab is not None:
        _activate_tab(base, tab.get("id", ""))
        try:
            if settle_url and settle_url not in (tab.get("url") or ""):
                c.cmd("Page.enable")
                _ensure_viewport(c)
                c.cmd("Page.navigate", {"url": settle_url})
            # Browser-level liveness — a stalled renderer is NOT a dead
            # tab; probes and cookie ops work through it, and navigation
            # revives it. Only a target that ignores even browser-level
            # commands gets replaced.
            if _wait_cmd_live(c):
                c.tab_id = tab.get("id", "")
                return fn(c)
        finally:
            c.close()
        # attached tab ignores even browser-level commands — dead target
        print("attached FB tab unresponsive — replacing", flush=True)
        _close_tab(base, tab.get("id", ""))
    tab = _open_fb_tab(base, url)
    created = True
    try:
        c = CDP(tab["webSocketDebuggerUrl"])
    except Exception as e:
        # fresh target raced away — one retry with a brand-new tab
        print(f"fresh FB tab connect failed ({e}) — retrying once",
              flush=True)
        _close_tab(base, tab.get("id", ""))
        tab = _open_fb_tab(base, url)
        c = CDP(tab["webSocketDebuggerUrl"])
    try:
        if not _wait_cmd_live(c):
            return {"ok": False, "reason": "tab-unresponsive"}
        time.sleep(3)
        c.tab_id = tab.get("id", "")
        return fn(c)
    finally:
        c.close()
        if created:
            _close_tab(base, tab.get("id", ""))


def probe_state(c):
    """Browser-level truth first: Storage.getCookies and the /json target
    URL are answered by the browser process — immune to the renderer
    main-thread stalls (80s+ under host RAM pressure) that starve
    Runtime.evaluate and used to misread live sessions as logged-out.
    The DOM eval remains as best-effort enrichment: when it lands, its
    verdict wins; when it stalls, the session cookies + URL decide."""
    base = _cdp_base()
    st = {"url": "", "loggedIn": False, "hasLoginForm": None,
          "checkpoint": False, "captcha": None, "needCode": None,
          "title": None, "dom": None, "sessionCookies": None}
    r = c.cmd("Storage.getCookies", {}, timeout=15)
    cookies_err = "_error" in r
    fb = {k.get("name") for k in r.get("cookies", [])
          if "facebook.com" in (k.get("domain") or "")}
    if not cookies_err:
        st["sessionCookies"] = sorted({"c_user", "xs"} & fb)
    has_pair = {"c_user", "xs"} <= fb
    st["url"] = _tab_url(base, getattr(c, "tab_id", "") or "")
    raw = _eval_quick(c, EVAL_STATE, timeout=12)
    dom = None
    if raw:
        try:
            dom = json.loads(raw)
        except Exception:
            dom = None
    if dom:
        st["dom"] = "ok"
        for k in ("hasLoginForm", "captcha", "needCode", "title"):
            if dom.get(k) is not None:
                st[k] = dom[k]
        if not st["url"]:
            st["url"] = dom.get("url") or ""
        st["checkpoint"] = bool(dom.get("checkpoint"))
        st["loggedIn"] = bool(dom.get("loggedIn")) or (
            has_pair and not st["checkpoint"])
    else:
        st["dom"] = "stalled"
        st["checkpoint"] = bool(CHECKPOINT_RE.search(st["url"]))
        st["loggedIn"] = bool(
            has_pair and not st["checkpoint"]
            and "/login" not in st["url"]
            and "identify" not in st["url"])
    if cookies_err and raw is None:
        # Neither browser-level cookies nor DOM answered — no basis for
        # any verdict. Keep the eval-failed sentinel so callers defer
        # rather than cookie-heal over a possibly-live session.
        st["url"] = "eval-failed"
        st["loggedIn"] = False
    elif not st["url"]:
        st["url"] = "url-unknown"
    return st


def cmd_status(_args):
    base = _cdp_base()
    if not base:
        print("no-cdp: tried localhost:9229, " + WSL_HOST_IP + ":9229, :9222")
        return 2
    cookies = _load_cookies()
    pair = {c.get("name") for c in cookies} >= {"c_user", "xs"}
    print(f"cdp: {base}")
    print(f"stored cookies: {len(cookies)} (c_user+xs: {'yes' if pair else 'NO'})")

    def fn(c):
        st = probe_state(c)
        print(f"page: {st.get('url')}")
        print(f"loggedIn: {st.get('loggedIn')}  checkpoint: "
              f"{st.get('checkpoint')}  captcha: {st.get('captcha')}  "
              f"needCode: {st.get('needCode')}  dom: {st.get('dom')}  "
              f"sessionCookies: {st.get('sessionCookies')}")
        return st
    with_fb_tab(base, fn)
    return 0


def cmd_capture(_args):
    base = _cdp_base()
    if not base:
        print("no-cdp")
        return 2

    def fn(c):
        st = probe_state(c)
        if not st.get("loggedIn"):
            print(f"not logged in ({st.get('url')}) — cannot capture")
            return {"ok": False}
        cookies = c.get_cookies(urls=["https://www.facebook.com",
                                      "https://facebook.com",
                                      "https://business.facebook.com"])
        if not cookies:
            cookies = [c for c in c.get_cookies()
                       if "facebook.com" in (c.get("domain") or "")]
        _save_cookies(cookies)
        names = {c["name"] for c in cookies}
        print(f"captured {len(cookies)} facebook cookies "
              f"(c_user={'c_user' in names}, xs={'xs' in names})")
        return {"ok": True, "count": len(cookies)}
    res = with_fb_tab(base, fn)
    return 0 if res.get("ok") else 3


def _heal_with_cookies(base):
    cookies = _load_cookies()
    if not any(c.get("name") == "xs" for c in cookies):
        return {"ok": False, "reason": "no-stored-cookies"}

    def fn(c):
        c.cmd("Network.enable")
        r = c.set_cookies(cookies)
        if "_error" in r:
            return {"ok": False, "reason": f"setCookies:{r['_error']}"}
        c.cmd("Page.enable")
        _ensure_viewport(c)
        c.cmd("Page.reload", {"ignoreCache": True})
        time.sleep(8)
        st = probe_state(c)
        return {"ok": bool(st.get("loggedIn")), "state": st,
                "reason": None if st.get("loggedIn")
                else "cookies-rejected"}
    return with_fb_tab(base, fn, settle_url=PROBE_URL)


def _drive_interstitials(c, rounds=4):
    """Click save-device/'This was me'/continue on checkpoint pages."""
    for _ in range(rounds):
        r = _eval_quick(c, EVAL_CLICKTHROUGH, timeout=15)
        if not r or r in ("skip", "no-button"):
            return r
        time.sleep(4)


def _ensure_viewport(c):
    """The debug Chrome window runs minimized/hidden — innerWidth/Height
    collapse to 0, every getBoundingClientRect box is degenerate, and
    'real' clicks land nowhere (the all-night 'inert click' symptom,
    verified 2026-11-29). Force a real viewport + visible state so click
    coordinates are meaningful. Idempotent."""
    try:
        c.cmd("Page.bringToFront", timeout=10)
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 1280, "height": 800,
            "deviceScaleFactor": 1, "mobile": False}, timeout=10)
    except Exception:
        pass


def _real_click_text(c, text):
    """Real mouse click (Input.dispatchMouseEvent) on the visible element
    whose trimmed innerText equals `text`. FB's chooser ignores synthetic
    JS .click(); trusted input events are required."""
    raw = _eval_quick(c, EVAL_BUTTON_BOX % json.dumps(text), timeout=15)
    if not raw:
        return False
    try:
        box = json.loads(raw)
    except Exception:
        return False
    try:
        c.cmd("Input.dispatchMouseEvent", {
            "type": "mouseMoved", "x": box["x"], "y": box["y"]},
            timeout=10)
    except Exception:
        pass
    for tp in ("mousePressed", "mouseReleased"):
        c.cmd("Input.dispatchMouseEvent", {
            "type": tp, "x": box["x"], "y": box["y"],
            "button": "left", "clickCount": 1}, timeout=15)
    return True


def _key_enter_text(c, text):
    """Keyboard fallback: focus the element labelled `text` and send a real
    Enter (rawKeyDown/char/keyUp). Meta's newer SPA surfaces accept Enter
    on a focused role=button even when dispatchMouseEvent lands but the
    handler never advances the page (verified 2026-11-29 on the
    recover/initiate picker)."""
    raw = _eval_quick(c, """(() => {
      const e = [...document.querySelectorAll(
        "[role=button],button,a,[role=link]")]
        .find(x => (x.innerText||"").trim() === %s);
      if (!e) return null;
      e.focus();
      return document.activeElement === e ? "focused" : null;
    })()""" % json.dumps(text), timeout=15)
    if raw != "focused":
        return False
    for tp in ("rawKeyDown", "char", "keyUp"):
        p = {"type": tp, "key": "Enter", "code": "Enter",
             "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13}
        if tp == "char":
            p["text"] = "\r"
        c.cmd("Input.dispatchKeyEvent", p, timeout=15)
    return True


def _dismiss_cookie_banner(c):
    """Accept FB's cookie-consent banner when it overlays the flow —
    it blocks the 2FA page render ('Invalid request' symptom)."""
    for label in ("Allow all cookies", "Allow optional cookies"):
        if _real_click_text(c, label):
            time.sleep(2)
            return True
    return False


def _fill_pass_and_login(c, pw):
    """Fill + submit the password-only 'Log into your Meta Account'
    dialog (saved profile preselected — no email field)."""
    r = _eval_quick(c, EVAL_FILL_PASS_ONLY % json.dumps(pw), timeout=20)
    if not (r and str(r).startswith("filled")):
        return False
    time.sleep(1)
    if _real_click_text(c, "Log in"):
        return True
    # fallback: JS click if the real-click box lookup raced a re-render
    return _eval_quick(c, """(() => {
      const b = [...document.querySelectorAll("div[role=button],button")]
        .find(e => e.offsetParent
          && (e.innerText || "").trim() === "Log in");
      if (!b) return "no-btn"; b.click(); return "clicked";
    })()""", timeout=15) == "clicked"


def _credential_login(base):
    # FB_LOGIN_ID (phone 306977777838) is the identifier bound to the Meta
    # Account holding the Themistoklis Baltzakis FB profile. The gmail in
    # FACEBOOK_USERNAME logs into a DIFFERENT Meta Account with no FB
    # profile — FB reports "isn't connected to an account" (verified
    # 2026-11-27, rules/AGENTS "FB identity for webview logins").
    user = (_env("FB_LOGIN_ID") or _env("FACEBOOK_USERNAME")
            or _env("FACEBOOK_EMAIL"))
    pw = _env("FACEBOOK_PASSWORD")
    if not (user and pw):
        return {"ok": False, "reason": "no-credentials"}

    def _submit_flow(c):
        """Navigate to the login page and submit creds through whichever
        gate FB presents: saved-profile chooser -> Meta Account password
        dialog, or the classic email+password form.
        Returns (ok, probe-dict)."""
        c.cmd("Page.enable")
        _ensure_viewport(c)
        c.cmd("Page.navigate", {"url": LOGIN_URL})
        print("navigated to login — waiting for form", flush=True)
        time.sleep(8)
        probe = {}
        gate_done = False
        chooser_clicks = 0
        for _ in range(14):
            if not _wait_eval_live(c, tries=3):
                continue
            _dismiss_cookie_banner(c)
            raw = _eval_quick(c, EVAL_GATE_PROBE, timeout=15)
            try:
                probe = json.loads(raw) if raw else {}
            except Exception:
                probe = {}
            if not probe:
                time.sleep(3)
                continue
            if not probe.get("e") and not probe.get("p") \
                    and probe.get("card"):
                # saved-profile chooser ("another profile" marker). "Continue"
                # resumes the remembered profile but loops forever when its
                # stored session is stale (verified 2026-11-29); after it
                # fails to advance, "Use another profile" reaches the
                # credential form this lane fills.
                if chooser_clicks == 0:
                    if _real_click_text(c, "Continue"):
                        print("profile chooser — clicked Continue",
                              flush=True)
                    else:
                        print("profile chooser — Continue not found yet",
                              flush=True)
                elif chooser_clicks == 1:
                    if _key_enter_text(c, "Continue"):
                        print("profile chooser — Enter on Continue",
                              flush=True)
                    elif _real_click_text(c, "Continue"):
                        print("profile chooser — clicked Continue (retry)",
                              flush=True)
                else:
                    if _real_click_text(c, "Use another profile") \
                            or _key_enter_text(c, "Use another profile"):
                        print("profile chooser — clicked Use another "
                              "profile", flush=True)
                    else:
                        print("profile chooser — alt-profile not found",
                              flush=True)
                chooser_clicks += 1
                gate_done = True
                time.sleep(4)
                continue
            gate_done = True
            if probe.get("p") and not probe.get("e"):
                # Meta Account password dialog — password only
                if _fill_pass_and_login(c, pw):
                    print("password dialog — submitted", flush=True)
                    return True, probe
                time.sleep(3)
                continue
            if probe.get("e"):
                # classic email+password form
                r = _eval_quick(
                    c, EVAL_LOGIN % (json.dumps(user), json.dumps(pw)),
                    timeout=25)
                if r == "submitted":
                    print("login form ready — submitted", flush=True)
                    return True, probe
                return False, {"login_eval": r}
            time.sleep(3)
        return False, probe

    def _swap_tab(c):
        """Renderer dead beyond reload — close the tab and open a fresh
        one at the login page. Checkpoint state is server-side, so the
        flow resumes on the new tab."""
        _close_tab(base, getattr(c, "tab_id", "") or "")
        c.close()
        tab = _open_fb_tab(base, LOGIN_URL)
        nc = CDP(tab["webSocketDebuggerUrl"])
        nc.tab_id = tab.get("id", "")
        if not _wait_eval_live(nc, tries=12):
            nc.close()
            return None
        nc.cmd("Page.enable")
        _ensure_viewport(nc)
        return nc

    def fn(c):
        ok, probe = _submit_flow(c)
        if not ok:
            reason = (f"login-eval:{probe['login_eval']}"
                      if probe.get("login_eval") else "no-login-form")
            return {"ok": False, "reason": reason, "state": probe}
        # post-submit flow: wait, click through interstitials, handle 2FA
        eval_fails = 0
        reloads = 0
        swaps = 0
        totp_tried = False
        for attempt in range(20):
            time.sleep(5)
            _dismiss_cookie_banner(c)
            st = probe_state(c)
            print(f"post-login poll {attempt}: url={st.get('url','')[:70]} "
                  f"in={st.get('loggedIn')} ckpt={st.get('checkpoint')} "
                  f"code={st.get('needCode')}", flush=True)
            if st.get("url") == "eval-failed" \
                    or st.get("dom") == "stalled":
                eval_fails += 1
                if eval_fails >= 3:
                    reloads += 1
                    if reloads >= 2 and swaps < 2:
                        # reload can't revive a dead renderer — replace
                        # the tab and resubmit credentials on the fresh
                        # one (seen 2026-11-12: reload looped 11 polls
                        # then gave up post-login-incomplete).
                        print("tab unrecoverable — swapping for a fresh tab",
                              flush=True)
                        nc = _swap_tab(c)
                        if nc is None:
                            return {"ok": False,
                                    "reason": "tab-swap-unresponsive"}
                        c = nc
                        swaps += 1
                        reloads = 0
                        eval_fails = 0
                        ok, probe = _submit_flow(c)
                        if not ok:
                            reason = (f"login-eval:{probe['login_eval']}"
                                      if probe.get("login_eval")
                                      else "no-login-form")
                            return {"ok": False, "reason": reason,
                                    "state": probe}
                        continue
                    # FB checkpoint pages can wedge the renderer — reload
                    # resumes the server-side checkpoint state.
                    print("tab wedged — reloading", flush=True)
                    c.cmd("Page.enable")
                    _ensure_viewport(c)
                    c.cmd("Page.reload", {"ignoreCache": True},
                          timeout=15)
                    eval_fails = 0
                    time.sleep(10)
                continue
            eval_fails = 0
            reloads = 0
            if st.get("loggedIn"):
                cookies = c.get_cookies(urls=[
                    "https://www.facebook.com", "https://facebook.com"])
                if cookies:
                    _save_cookies(cookies)
                return {"ok": True, "captured": len(cookies or []),
                        "state": st}
            if st.get("captcha"):
                return {"ok": False, "reason": "captcha", "state": st}
            if st.get("needCode"):
                code = None
                if not totp_tried:
                    totp_tried = True
                    code = _fb_totp_code()
                    if code:
                        _eval_quick(c, EVAL_PICK_METHOD, timeout=15)
                        time.sleep(2)
                if not code:
                    code = _fb_sms_code()
                    if not code:
                        return {"ok": False,
                                "reason": "2fa-no-code-source",
                                "state": st}
                _eval_quick(c, EVAL_2FA % json.dumps(code), timeout=25)
                continue
            _drive_interstitials(c, rounds=2)
        st = probe_state(c)
        return {"ok": False,
                "reason": "post-login-incomplete",
                "state": st}
    return with_fb_tab(base, fn, settle_url=LOGIN_URL)


def _mem_available_mb() -> int | None:
    """Free RAM in MB. The wedged renderers live in Windows Chrome, so
    prefer the Windows host's FreePhysicalMemory over WSL's own
    MemAvailable (which looks healthy while the host starves).
    Reads the shared file host_gates_check refreshes every 10min first —
    avoids a powershell.exe spawn (console flash) on every */30 cron pass."""
    shared = os.path.expanduser(
        "~/.local/state/host-gates-ops/host-ram-available-mb")
    try:
        if time.time() - os.path.getmtime(shared) < 900:
            return int(open(shared).read().strip())
    except Exception:
        pass
    ps = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
    if os.path.exists(ps):
        try:
            out = subprocess.run(
                [ps, "-NoProfile", "-Command",
                 "[math]::Floor((Get-CimInstance Win32_OperatingSystem)"
                 ".FreePhysicalMemory/1KB)"],
                capture_output=True, text=True, timeout=20)
            val = int((out.stdout or "").strip())
            if val > 0:
                return val
        except Exception:
            pass
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except Exception:
        pass
    return None


def _watch_backoff():
    """Defer while cdp-debug-watch reports a :9229 wedge/restart.

    The watch (*/10) writes ~/.local/state/cdp-debug-watch.json: down=true
    while its restart loop runs; last_ok is the last healthy roundtrip
    epoch. A stale last_ok (>12min) means the watch is mid-restart — a
    heal driving CDP then piles tabs onto a wedging chrome and triggers
    the wedge->restart->wedge loop (26 cycles on 2026-11-28).
    """
    try:
        st = json.loads(open(os.path.expanduser(
            "~/.local/state/cdp-debug-watch.json")).read())
    except Exception:
        return None
    if st.get("down"):
        return "watch: down (restart in progress)"
    last_ok = float(st.get("last_ok") or 0)
    if last_ok and time.time() - last_ok > 12 * 60:
        return f"watch: last_ok {int(time.time() - last_ok)}s stale"
    return None


def cmd_heal(_args):
    # FB checkpoint/login pages are heavy — on a RAM-starved host the
    # renderer wedges mid-flow (2026-11-12: every attempt died on the
    # checkpoint page). Defer instead of burning an attempt + leaving
    # wedged tabs; the */30 cron retries when pressure drops.
    avail = _mem_available_mb()
    if avail is not None and avail < 2500:
        print(f"ram-too-low ({avail}MB available < 2500) — deferring heal")
        return 0
    wb = _watch_backoff()
    if wb:
        print(f"{wb} — deferring heal")
        return 0
    base = _cdp_base()
    if not base:
        print("no-cdp")
        return 2

    def check(c):
        return probe_state(c)
    st = with_fb_tab(base, check)
    if st.get("loggedIn"):
        print("already logged in")
        _save_state({**_state(), "last_result": "ok"})
        return 0
    if st.get("url") == "eval-failed":
        # A wedged renderer is NOT evidence of logout — cookie-heal on a
        # live session clobbers fresh c_user/xs with the stored set.
        # Reload once to revive, re-probe; only then trust the verdict.
        def recheck(c):
            c.cmd("Page.enable")
            c.cmd("Page.reload", {"ignoreCache": True})
            time.sleep(8)
            return probe_state(c)
        st = with_fb_tab(base, recheck)
        if st.get("loggedIn"):
            print("already logged in (after reload)")
            _save_state({**_state(), "last_result": "ok"})
            return 0
        if st.get("url") == "eval-failed":
            print("probe unresponsive — deferring heal")
            _save_state({**_state(),
                         "last_result": "defer:renderer-wedged"})
            return 0
    print(f"logged out ({st.get('url')}) — attempting cookie heal")
    res = _heal_with_cookies(base)
    if res.get("ok"):
        print("cookie heal succeeded")
        _save_state({**_state(), "last_heal": time.time(),
                     "last_result": "cookie-heal-ok"})
        return 0
    print(f"cookie heal failed: {res.get('reason')}")
    res2 = _credential_login(base)
    if res2.get("ok"):
        print(f"credential login succeeded "
              f"({res2.get('captured', 0)} cookies stored)")
        _save_state({**_state(), "last_heal": time.time(),
                     "last_result": "credential-login-ok"})
        return 0
    st = res2.get("state") or {}
    reason = (res2.get("reason")
              or "still-logged-out") + f"@{(st.get('url') or '')[:60]}"
    print(f"credential login failed: {reason} — human needed")
    prev = _state()
    _save_state({**prev, "last_heal": time.time(),
                 "last_result": f"human-needed:{reason}"})
    last_reason = prev.get("last_alert_reason", "")
    last_ts = prev.get("last_alert_ts", 0)
    if reason != last_reason or time.time() - last_ts > 6 * 3600:
        _alert("FB :9229 debug-browser session logged out — auto-heal "
               f"failed ({reason}). One manual facebook.com login in the "
               "debug Chrome restores OAuth consent + billing lanes; then "
               "run fb_session_heal.py capture.")
        _save_state({**_state(), "last_alert_reason": reason,
                     "last_alert_ts": time.time()})
    return 3


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=
                                 argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", nargs="?", default="status",
                    choices=["status", "capture", "heal"])
    args = ap.parse_args()
    return {"status": cmd_status, "capture": cmd_capture,
            "heal": cmd_heal}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
