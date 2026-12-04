#!/usr/bin/env python3
"""meta_password_verify.py — non-destructive Meta Account password probe.

Answers "is <pw> the CURRENT Meta Account password?" without changing
anything and without a login attempt (no checkpoint risk).

Technique (verified live 2026-12-04): Accounts Center → Change password
→ fill Current password + New password + Re-type with the SAME value →
submit. Meta validates the current password server-side BEFORE the
"must be different" check:

  - "New password must be different from current password" /
    "You cannot reuse a password"  → CURRENT PASSWORD IS CORRECT
  - "incorrect" / "wrong password"  → CURRENT PASSWORD IS WRONG
  - any other outcome               → inconclusive, inspect manually

The password is read from env (META_ACCOUNT_PASSWORD, falling back to
FACEBOOK_PASSWORD) or --password-file; it is never printed.

Drive: phone Chrome CDP (:9555 forward) for the DOM fill + JS submit,
then uiautomator tap fallback if the Bloks submit doesn't fire.

Prereqs: ADB_SERIAL env (default 100.84.31.85:5555 — port ROTATES,
scan 30000-50000 if refused), phone unlocked, Chrome installed,
websocket-client. Run from WSL.

Usage:
    meta_password_verify.py                  # probe env password
    meta_password_verify.py --password-file F # read pw from file

Exit codes: 0 valid / 1 invalid / 2 inconclusive / 3 infra-error.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request

ADB_SERIAL = os.environ.get("ADB_SERIAL", "100.84.31.85:5555")
os.environ["ADB_SERIAL"] = ADB_SERIAL
REPO = os.path.expanduser("~/cu130-slim")
sys.path.insert(0, os.path.join(
    REPO, ".devin/skills/phone-web-auth-ops/scripts"))
import phone_cdp  # noqa: E402

CHANGE_URL = ("https://accountscenter.meta.com/"
              "password_and_security/password/change")
VALID_MARKERS = ("must be different", "cannot reuse")
INVALID_MARKERS = ("incorrect", "wrong password", "doesn't match",
                   "does not match")


def load_password() -> str | None:
    if "--password-file" in sys.argv:
        p = sys.argv[sys.argv.index("--password-file") + 1]
        try:
            return open(os.path.expanduser(p)).read().strip()
        except OSError as exc:
            print(f"cannot read --password-file: {exc}",
                  file=sys.stderr)
            sys.exit(3)
    env_path = os.path.join(REPO, ".env")
    if os.path.exists(env_path):
        for line in open(env_path):
            m = re.match(
                r"(META_ACCOUNT_PASSWORD|FACEBOOK_PASSWORD)=(.*)",
                line.strip())
            if m:
                return m.group(2).strip().strip("\"'")
    return None


def adb(*args):
    return subprocess.run(["adb", "-s", ADB_SERIAL, *args],
                          capture_output=True, text=True, timeout=30)


def chrome_front():
    adb("shell", "monkey -p com.android.chrome "
                  "-c android.intent.category.LAUNCHER 1")
    time.sleep(2)


def ui_tap_text(text: str) -> bool:
    """uiautomator tap on a node whose text/desc matches (real touch)."""
    adb("shell", "uiautomator", "dump", "/sdcard/ui.xml")
    time.sleep(1)
    xml = adb("shell", "cat", "/sdcard/ui.xml").stdout
    # uiautomator XML: double-quoted attrs; label lives in text OR
    # content-desc; bounds is the LAST attr before the node closes.
    for attr in ("text", "content-desc"):
        for m in re.finditer(
                r'%s="%s"[^>]*?bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"'
                % (attr, re.escape(text)), xml):
            x1, y1, x2, y2 = m.groups()
            adb("shell", "input", "tap",
                str((int(x1) + int(x2)) // 2),
                str((int(y1) + int(y2)) // 2))
            return True
    return False


def main() -> int:
    pw = load_password()
    if not pw:
        print("no Meta Account password in env/file")
        return 3

    phone_cdp.forward()
    chrome_front()
    tid = phone_cdp.new_tab(CHANGE_URL)
    time.sleep(8)

    tabs = phone_cdp.tabs()
    t = next((x for x in tabs if x["id"] == tid), None) or next(
        (x for x in tabs if "password/change" in x.get("url", "")), None)
    if not t:
        print("change-password tab not found")
        return 3
    tab = phone_cdp.Tab(t["webSocketDebuggerUrl"])
    tab.ws.settimeout(20)
    ev = lambda e: tab.evaluate(e)

    url = ev("location.href") or ""
    if "password/change" not in url:
        # may have bounced to login — the Accounts Center session is cold
        print("bounced off change-password page:", url[:100])
        return 2

    body = (ev("document.body.innerText") or "").lower()
    if "current password" not in body:
        print("unexpected page state:", body[:200])
        return 2

    # Fill current + new + retype with the SAME candidate password.
    fill_js = (
        "(()=>{const ins=[...document.querySelectorAll("
        "'input[type=password]')].filter(i=>i.getClientRects().length);"
        "if(ins.length<3)return 'only '+ins.length;"
        "const set=(el,v)=>{const s=Object.getOwnPropertyDescriptor("
        "HTMLInputElement.prototype,'value').set;"
        "s.call(el,v);el.dispatchEvent(new Event('input',{bubbles:true}));"
        "el.dispatchEvent(new Event('change',{bubbles:true}));};"
        "set(ins[0],%s);set(ins[1],%s);set(ins[2],%s);return 'filled'})()"
        % (json.dumps(pw), json.dumps(pw), json.dumps(pw)))
    r = ev(fill_js)
    print("fill:", r)
    if r != "filled":
        return 3
    time.sleep(1)

    # JS click first; fall back to uiautomator tap (real touch).
    clicked = ev(
        "(()=>{const e=[...document.querySelectorAll("
        "'div[role=button],button')].filter(e=>e.getClientRects().length"
        "&&/^change password$/i.test((e.innerText||'').trim()));"
        "if(!e.length)return 'nobtn';e[e.length-1].click();return 'ok'})()")
    print("submit(js):", clicked)
    time.sleep(6)
    body = (ev("document.body.innerText") or "").lower()
    if not any(k in body for k in VALID_MARKERS + INVALID_MARKERS):
        # JS click may not have fired — real tap via uiautomator
        if ui_tap_text("Change password") or ui_tap_text("OK"):
            time.sleep(6)
            body = (ev("document.body.innerText") or "").lower()

    if any(k in body for k in INVALID_MARKERS):
        print("RESULT: INVALID — Meta rejected the current password")
        return 1
    if any(k in body for k in VALID_MARKERS):
        print("RESULT: VALID — password accepted "
              "(same-value reuse blocked, nothing changed)")
        return 0
    print("RESULT: inconclusive —", body[:300])
    return 2


if __name__ == "__main__":
    sys.exit(main())
