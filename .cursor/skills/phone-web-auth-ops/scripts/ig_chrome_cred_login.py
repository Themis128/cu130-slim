#!/usr/bin/env python3
"""ig_chrome_cred_login.py — unattended credential login to instagram.com
on phone Chrome, as a SPECIFIC account (default cloudless.gr).

Chain: open login page -> fill user/pass from .env (never printed) ->
submit -> classify outcome -> if 2FA challenge, self-read the SMS code
off the phone notification shade (adb dumpsys, works screen-off) ->
fill + continue -> verify logged in.

Safety contract:
- ONE password attempt per run, ONE 2FA fill per run. Never retries hot.
- Any checkpoint/suspicious/unusual surface -> exit 6 with evidence.
  Never hammer Meta walls (standing rule).
- Runs only when the phone foreground is idle (caller enforces).

Exit codes: 0 logged in / 3 no login form / 4 bad password /
5 2FA code never arrived / 6 checkpoint wall / 7 timeout / 8 2FA submit
rejected.

Run from WSL cron lane. Requires: adb endpoint live, FB_PASSWORD (or
FACEBOOK_PASSWORD) in ~/cu130-slim/.env.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import phone_cdp  # noqa: E402

ENV_PATH = os.path.expanduser("~/cu130-slim/.env")
LOG = os.path.expanduser("~/ig_cred_login.log")


def log(msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def env_password() -> str | None:
    try:
        for line in open(ENV_PATH, encoding="utf-8", errors="replace"):
            for key in ("FB_PASSWORD=", "FACEBOOK_PASSWORD="):
                if line.startswith(key):
                    val = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if val:
                        return val
    except Exception:
        pass
    return None


FILL_JS = """(()=>{
const fill=(sel,val)=>{
  const el=document.querySelector(sel);
  if(!el)return 'missing:'+sel;
  const s=Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value').set;
  el.focus();s.call(el,val);el.dispatchEvent(new Event('input',{bubbles:true}));
  return 'ok';
};
return fill(%s,%s)+'|'+fill(%s,%s);
})()"""


def shot(tab) -> tuple[str, str]:
    try:
        url = tab.evaluate("location.href") or ""
        body = tab.evaluate("document.body ? document.body.innerText.slice(0,600) : ''") or ""
        return url, body
    except Exception:
        return "", ""


def newest_ig_code(max_age_s: int = 180) -> str | None:
    """Read the newest Instagram/Meta SMS code off the notification shade."""
    r = phone_cdp.adb("shell", "dumpsys", "notification", "--noredact")
    if r.returncode != 0:
        return None
    txt = r.stdout
    # IG SMS: "123456 is your Instagram code" / "Use 123 456 for two-factor" /
    # WhatsApp-delivered: "123-456 is your Instagram code"
    pats = [
        r"(\d{3})[\s\-](\d{3})\s*(?:is your|for)\s*(?:instagram|two-factor)",
        r"(?:instagram|ig)\D{0,30}?(\d{6})",
        r"(\d{6})\s*is your instagram",
        r"use\s+(\d{6})\s+for two-factor",
    ]
    low = txt.lower()
    for pat in pats:
        m = re.findall(pat, low)
        if m:
            g = m[-1]
            code = "".join(g) if isinstance(g, tuple) else g
            if len(code) == 6 and code.isdigit():
                return code
    # fallback: any 6-digit near 'instagram' notification block
    blocks = re.split(r"NotificationRecord", txt)
    for b in reversed(blocks):
        if "instagram" in b.lower() or "facebook" in b.lower():
            m = re.search(r"\b(\d{6})\b", b)
            if m:
                return m.group(1)
    return None


def wake_phone() -> None:
    phone_cdp.adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
    phone_cdp.adb("shell", "input", "keyevent", "82")  # menu nudges shade


def main() -> int:
    user = sys.argv[1] if len(sys.argv) > 1 else "cloudless.gr"
    pw = env_password()
    if not pw:
        log("no password in .env (FB_PASSWORD/FACEBOOK_PASSWORD)")
        return 3
    log(f"cred login start for {user}")

    phone_cdp.forward()
    tid = phone_cdp.new_tab("https://www.instagram.com/accounts/login/")
    time.sleep(7)
    t = next((x for x in phone_cdp.tabs() if x["id"] == tid), None)
    if not t:
        cands = [x for x in phone_cdp.tabs() if "instagram.com" in x.get("url", "")]
        t = cands[0] if cands else None
    if not t:
        log("no instagram tab")
        return 3
    tab = phone_cdp.Tab(t["webSocketDebuggerUrl"])
    tab.ws.settimeout(25)

    url, body = shot(tab)
    log(f"landed: {url[:80]} | {body[:100].replace(chr(10),' ')}")
    if "login" not in url and "challenge" not in url:
        # maybe a live session already — check whose
        html = tab.evaluate("document.documentElement.innerHTML.slice(0,150000)") or ""
        if user in html:
            log(f"already logged in as {user}")
            return 0
        # wrong/no account — clear IG cookies and reload the form
        tab.call("Network.enable")
        for dom in (".instagram.com", "instagram.com", "www.instagram.com"):
            for name in ("sessionid", "ds_user_id", "csrftoken", "ig_did", "mid", "datr", "fr", "sb"):
                try:
                    tab.call("Network.deleteCookies", {"name": name, "domain": dom}, retries=1)
                except Exception:
                    pass
        tab.navigate("https://www.instagram.com/accounts/login/")
        time.sleep(6)
        url, body = shot(tab)
        log(f"post-clear: {url[:80]}")

    has_form = tab.evaluate("!!document.querySelector(\"input[name='username']\")")
    if not has_form:
        url, body = shot(tab)
        log(f"no login form: {url[:80]} | {body[:120].replace(chr(10),' ')}")
        return 3

    res = tab.evaluate(FILL_JS % (json.dumps("input[name='username']"), json.dumps(user),
                                  json.dumps("input[name='password']"), json.dumps(pw)))
    log(f"fill: {res}")
    tab.evaluate("document.querySelector(\"input[name='password']\")?.focus(); 'ok'")
    phone_cdp.adb("shell", "input", "keyevent", "66")  # Enter submits Bloks form
    log("submitted, polling outcome")
    del pw  # never keep longer than needed

    for i in range(20):
        time.sleep(4)
        url, body = shot(tab)
        low = (url + " " + body).lower()
        clean = body[:140].replace("\n", " ")
        log(f"poll{i}: {url[:80]} | {clean}")
        if "two_step" in url or "verification" in low or "security code" in low or "enter the code" in low:
            log("2FA challenge detected")
            return do_2fa(tab)
        if "incorrect" in low or "wrong password" in low or "password was incorrect" in low:
            log("BAD-PASSWORD — stopping (no retry)")
            return 4
        if "challenge" in url or "suspicious" in low or "unusual" in low or "confirm" in low and "you" in low:
            log(f"CHECKPOINT wall — evidence: {url[:90]} | {clean}")
            return 6
        if url.rstrip("/").endswith("instagram.com") or "instagram.com/?" in url:
            html = tab.evaluate("document.documentElement.innerHTML.slice(0,150000)") or ""
            if user in html:
                log(f"LOGGED-IN as {user}")
                return 0
            log("logged in but wrong account? evidence captured")
            return 6
    log("timeout waiting for outcome")
    return 7


def do_2fa(tab) -> int:
    # identify method text then wait for SMS code on the shade
    url, body = shot(tab)
    log(f"2fa surface: {body[:160].replace(chr(10),' ')}")
    wake_phone()
    deadline = time.time() + 100
    code = None
    while time.time() < deadline:
        code = newest_ig_code()
        if code:
            break
        time.sleep(5)
    if not code:
        log("no SMS code arrived in 100s — may need backup-code/TOTP lane")
        return 5
    log(f"code acquired (len {len(code)})")
    fill = tab.evaluate(
        "(()=>{const el=document.querySelector('input[name=\"verificationCode\"]')"
        "||document.querySelector('input[inputmode=\"numeric\"]')"
        "||document.querySelector('input[type=\"tel\"]')"
        "||document.querySelectorAll('input')[0];"
        "if(!el)return 'missing';"
        "const s=Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value').set;"
        "el.focus();s.call(el," + json.dumps(code) + ");"
        "el.dispatchEvent(new Event('input',{bubbles:true}));return 'ok'})()")
    log(f"2fa fill: {fill}")
    phone_cdp.adb("shell", "input", "keyevent", "66")
    for i in range(10):
        time.sleep(4)
        url, body = shot(tab)
        if "two_step" not in url and "challenge" not in url:
            log(f"2fa cleared -> {url[:80]}")
            return 0
        low = body.lower()
        if "incorrect" in low or "wrong" in low:
            log("2fa code rejected")
            return 8
    log("2fa submit unclear — timeout")
    return 7


if __name__ == "__main__":
    sys.exit(main())
