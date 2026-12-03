#!/usr/bin/env python3
"""phone_fb_login.py — unattended Facebook login + OAuth consent on phone Chrome.

Uses the trusted Galaxy S22+ Chrome session for web-only OAuth consent surfaces.
Credentials come from env only and are never printed:
  FB_LOGIN_EMAIL / FACEBOOK_USERNAME / FB_EMAIL
  FB_LOGIN_PASSWORD / FACEBOOK_PASSWORD / FB_PASSWORD / FB_PASS
  META_TOTP_SECRET / META_TOTP_SECRET_AC / META_TOTP_SECRET_IG

Exit: 0 callback reached, 3 login wall/approval gate needing human, 4 failed,
5 usage/config.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import struct
import subprocess
import sys
import time
import urllib.parse

REPO = os.path.expanduser("~/cu130-slim")
sys.path.insert(0, os.path.join(REPO, ".devin/skills/phone-web-auth-ops/scripts"))
import phone_cdp  # noqa: E402

CALLBACK_RE = re.compile(r"/api/v1/auth/oauth/[^/?]+/callback")
LOGIN_RE = re.compile(r"facebook\.com/(login|checkpoint|recover)|m\.facebook\.com/\?", re.I)


def env_first(*names: str) -> str:
    for n in names:
        v = os.environ.get(n, "").strip()
        if v:
            return v
    return ""


def totp(secret: str, period: int = 30, digits: int = 6) -> str:
    key = base64.b32decode(re.sub(r"\s+", "", secret).upper())
    ctr = int(time.time() // period)
    msg = struct.pack(">Q", ctr)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def sh_adb(*args: str) -> None:
    serial = os.environ.get("ADB_SERIAL", "RFCTA0AEKZP")
    subprocess.run(["adb", "-s", serial, *args], capture_output=True, timeout=10)


def js_fill(selector: str, value: str) -> str:
    return """(()=>{
const el=document.querySelector(%s);
if(!el)return 'nf';
const proto=el.tagName==='TEXTAREA'?HTMLTextAreaElement.prototype:HTMLInputElement.prototype;
const s=Object.getOwnPropertyDescriptor(proto,'value').set;
el.focus(); s.call(el,%s);
el.dispatchEvent(new Event('input',{bubbles:true}));
el.dispatchEvent(new Event('change',{bubbles:true}));
return 'ok'})()""" % (json.dumps(selector), json.dumps(value))


CLICK_TEXT_JS = """((want)=>{
const bad=/cancel|decline|not now|maybe later|back|forgot|create new/i;
const els=[...document.querySelectorAll('button,[role=button],div[tabindex],a,input[type=submit]')]
 .filter(e=>e.getClientRects().length);
const tx=e=>((e.innerText||e.value||e.getAttribute('aria-label')||'').trim());
const exact=els.find(e=>tx(e).toLowerCase()===want.toLowerCase()&&!bad.test(tx(e)));
const part=els.find(e=>tx(e).toLowerCase().includes(want.toLowerCase())&&!bad.test(tx(e)));
const el=exact||part;
if(!el)return 'nf';
el.click(); return 'clicked:'+tx(el).slice(0,60);
})(%s)"""


def tap_text(tab, text: str) -> str:
    """Trusted tap at the center of a visible control. Bloks ignores JS clicks."""
    probe = """(()=>{
const want=%s.toLowerCase();
const bad=/cancel|decline|not now|maybe later|back|forgot|create new/i;
const els=[...document.querySelectorAll('button,[role=button],div[tabindex],a,input[type=submit]')]
 .filter(e=>e.getClientRects().length);
const tx=e=>((e.innerText||e.value||e.getAttribute('aria-label')||'').trim());
const exact=els.find(e=>tx(e).toLowerCase()===want&&!bad.test(tx(e)));
const part=els.find(e=>tx(e).toLowerCase().includes(want)&&!bad.test(tx(e)));
const el=exact||part;
if(!el)return 'nf';
el.scrollIntoView({block:'center'});
const b=el.getBoundingClientRect();
return JSON.stringify({x:b.x+b.width/2,y:b.y+b.height/2,label:tx(el).slice(0,60)});
})()""" % json.dumps(text)
    raw = tab.evaluate(probe) or "nf"
    if raw == "nf":
        return "nf"
    try:
        xy = json.loads(raw)
    except Exception:
        return "nf"
    x, y = xy["x"], xy["y"]
    for ev in ("touchStart", "touchEnd"):
        tab.call("Input.dispatchTouchEvent",
                 {"type": ev, "touchPoints": [{"x": x, "y": y, "id": 0}]})
    for ev in ("mousePressed", "mouseReleased"):
        tab.call("Input.dispatchMouseEvent",
                 {"type": ev, "x": x, "y": y, "button": "left", "clickCount": 1})
    return "tapped:" + xy.get("label", text)


def click_text(tab, text: str) -> str:
    r = tap_text(tab, text)
    if r.startswith("tapped"):
        return r
    return tab.evaluate(CLICK_TEXT_JS % json.dumps(text)) or "nf"


def snapshot(tab) -> dict:
    raw = tab.evaluate("""(()=>JSON.stringify({
url:location.href,
title:document.title||'',
text:(document.body&&document.body.innerText||'').slice(0,1600),
inputs:[...document.querySelectorAll('input')].map(i=>({name:i.name,type:i.type,id:i.id,inputMode:i.inputMode,aria:i.getAttribute('aria-label')||'',placeholder:i.placeholder||''})).slice(0,12),
buttons:[...document.querySelectorAll('button,[role=button],a,input[type=submit]')].map(e=>((e.innerText||e.value||e.getAttribute('aria-label')||'').trim())).filter(Boolean).slice(0,30)
}))()""") or "{}"
    try:
        return json.loads(raw)
    except Exception:
        return {"url": "", "text": "", "inputs": [], "buttons": []}


def fill_first_code_input(tab, code: str) -> str:
    js = """(()=>{
const inp=[...document.querySelectorAll('input')].find(i=>i.type!=='hidden'&&(i.type==='text'||i.type==='tel'||i.inputMode==='numeric'||/code/i.test((i.name||'')+(i.id||'')+(i.placeholder||'')+(i.getAttribute('aria-label')||''))));
if(!inp)return 'nf';
const s=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set;
inp.focus(); s.call(inp,%s);
inp.dispatchEvent(new Event('input',{bubbles:true}));
inp.dispatchEvent(new Event('change',{bubbles:true}));
return 'ok'})()""" % json.dumps(code)
    return tab.evaluate(js) or "nf"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="https://m.facebook.com/login.php")
    ap.add_argument("--timeout", type=int, default=240)
    args = ap.parse_args()

    email = env_first("FB_LOGIN_EMAIL", "FACEBOOK_USERNAME", "FB_EMAIL")
    password = env_first("FB_LOGIN_PASSWORD", "FACEBOOK_PASSWORD", "FB_PASSWORD", "FB_PASS")
    secret = env_first("META_TOTP_SECRET", "META_TOTP_SECRET_AC", "META_TOTP_SECRET_IG")
    if not email or not password:
        print("missing Facebook login env")
        return 5

    phone_cdp.forward()
    phone_cdp.front()
    tid = phone_cdp.new_tab(args.url)
    time.sleep(5)
    tabs = phone_cdp.tabs()
    t = next((x for x in tabs if x.get("id") == tid), None) or tabs[-1]
    tab = phone_cdp.Tab(t["webSocketDebuggerUrl"])
    tab.ws.settimeout(25)

    deadline = time.time() + args.timeout
    login_submitted = False
    totp_filled_at = 0.0
    consent_clicks = 0
    last_state = ""
    while time.time() < deadline:
        snap = snapshot(tab)
        url = snap.get("url") or ""
        text = snap.get("text") or ""
        low = text.lower()
        state = url.split("?", 1)[0] + "|" + "|".join(snap.get("buttons", [])[:8])
        if state != last_state:
            print("[state]", url[:110])
            print("[text]", text.replace("\n", " | ")[:240])
            print("[buttons]", snap.get("buttons", [])[:12])
            last_state = state

        if CALLBACK_RE.search(url):
            print("[callback] platform callback reached (code redacted)")
            return 0

        # Plain OAuth/FBE consent. Click only affirmative narrow controls.
        if re.search(r"continue as|would you like to continue|previously connected|allow .*access|cloudless.*receive|instagram account", low, re.I):
            for label in ("Continue as", "Allow", "Continue", "Confirm"):
                r = click_text(tab, label)
                if r.startswith("clicked"):
                    consent_clicks += 1
                    print("[consent]", r)
                    time.sleep(4)
                    break
            else:
                time.sleep(3)
            continue

        # Login form: fill fresh each time until submitted.
        inputs = snap.get("inputs") or []
        has_login = any(i.get("name") == "email" or i.get("id") == "m_login_email" for i in inputs)
        has_pass = any(i.get("name") == "pass" or i.get("type") == "password" for i in inputs)
        if has_login and has_pass and not login_submitted:
            print("[login] filling credentials")
            print(" email:", tab.evaluate(js_fill('input[name="email"],#m_login_email', email)))
            print(" pass:", tab.evaluate(js_fill('input[name="pass"],#m_login_password', password)))
            r = click_text(tab, "Log in")
            print("[login]", r)
            if not r.startswith("clicked"):
                sh_adb("shell", "input", "keyevent", "66")
            login_submitted = True
            time.sleep(7)
            continue

        # 2FA picker: prefer authentication app/TOTP; avoid passkey/WhatsApp.
        if re.search(r"two-factor|two step|authentication|verification|approve your login|check your notifications|enter the code", low, re.I):
            code_input = any(i.get("type") in ("text", "tel", "number") or i.get("inputMode") == "numeric" for i in inputs)
            if not code_input:
                for label in ("Try another way", "Use a different method", "Authentication app", "Use authentication app", "Continue"):
                    r = click_text(tab, label)
                    if r.startswith("clicked"):
                        print("[2fa]", r)
                        time.sleep(4)
                        break
                else:
                    if re.search(r"tap \d+|open the notification|check your notifications", low):
                        print("[human-gate] number-match/device approval")
                        return 3
                    time.sleep(3)
                continue
            if secret and time.time() - totp_filled_at > 25:
                print("[2fa] filling TOTP")
                print(" fill:", fill_first_code_input(tab, totp(secret)))
                totp_filled_at = time.time()
                time.sleep(1)
                r = click_text(tab, "Continue")
                if not r.startswith("clicked"):
                    r = click_text(tab, "Submit")
                print("[2fa-submit]", r)
                time.sleep(7)
                continue

        # Save-login/trust-device interstitials.
        if re.search(r"save your login|trust this device|remember this browser|save browser", low, re.I):
            for label in ("Save", "Trust", "Continue", "OK"):
                r = click_text(tab, label)
                if r.startswith("clicked"):
                    print("[interstitial]", r)
                    time.sleep(4)
                    break
            continue

        if re.search(r"incorrect|wrong password|try again|temporarily blocked|unusual activity", low, re.I):
            print("[failed]", text.replace("\n", " | ")[:220])
            return 4

        time.sleep(4)

    print("[timeout]")
    return 4


if __name__ == "__main__":
    sys.exit(main())
