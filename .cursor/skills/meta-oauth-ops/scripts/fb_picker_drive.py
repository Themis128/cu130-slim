#!/usr/bin/env python3
"""fb_picker_drive.py — drive the sidecar picker -> Meta-account dialog ->
submit chain via trusted /debug/click coords, then report the landing.

Built for the 2026-12-01 checkpoint loop where locator/text clicks get
intercepted by the regenerating EU cookie banner and React validation
rejects synthetic .value writes (native setter + input event required).

Endpoints used (docker exec node fetch — sidecar port is loopback-only):
  GET  /debug/page-text, /debug/buttons, /debug/inputs
  POST /debug/eval {script}, /debug/click {x,y}, /debug/navigate {url}
  GET  /session/validate

Usage:
  fb_picker_drive.py            # one pass: navigate -> consent -> Continue
                                # -> fill -> Log in -> report landing
"""
import json
import os
import re
import subprocess
import sys
import time

SIDECAR_CONTAINER = os.environ.get(
    "FB_SIDECAR_CONTAINER", "facebook-browser-sidecar")


def sidecar(path, payload=None, timeout=60):
    js = ("let d='';process.stdin.on('data',c=>d+=c).on('end',async()=>{"
          "const r=JSON.parse(d);"
          "const res=await fetch('http://localhost:9226'+r.path,{"
          "method:r.method,headers:{'Content-Type':'application/json'},"
          "body:r.body?JSON.stringify(r.body):undefined});"
          "process.stdout.write(await res.text());})")
    req = json.dumps({"path": path,
                      "method": "POST" if payload is not None else "GET",
                      "body": payload})
    try:
        out = subprocess.run(
            ["docker", "exec", "-i", SIDECAR_CONTAINER, "node", "-e", js],
            input=req, capture_output=True, text=True, timeout=timeout)
        if out.returncode != 0:
            return {}
        return json.loads(out.stdout or "{}")
    except Exception:
        return {}


def env_pw():
    for p in ("/home/tbaltzakis/cu130-slim/.env", os.path.expanduser("~/.env")):
        try:
            m = re.search(r"^FACEBOOK_PASSWORD=(.*)$", open(p).read(), re.M)
            if m:
                return m.group(1).strip().strip('"').strip("'")
        except OSError:
            pass
    return ""


def ev(script, timeout=45):
    r = sidecar("/debug/eval", {"script": script}, timeout=timeout)
    return str(r.get("result") or "")


def click(x, y):
    return sidecar("/debug/click", {"x": x, "y": y}, timeout=45)


def text():
    return sidecar("/debug/page-text", timeout=45).get("text", "")


RECT_JS = (
    "var rx=new RegExp(RX,'i');"
    "var bs=[].slice.call(document.querySelectorAll('div[role=button],button,span,a'))"
    ".filter(function(e){return rx.test((e.innerText||'').trim())&&e.getClientRects().length});"
    "if(!bs.length){'NO_BTN'}else{var r=bs[0].getBoundingClientRect();"
    "JSON.stringify({x:r.x+r.width/2,y:r.y+r.height/2})}"
)

FILL_JS = (
    "var inp=[].slice.call(document.querySelectorAll('input[type=password]'))"
    ".filter(function(i){return i.getClientRects().length})[0];"
    "if(!inp){'NO_INPUT'}else{"
    "var set=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set;"
    "inp.focus();set.call(inp,'PW');"
    "inp.dispatchEvent(new Event('input',{bubbles:true}));"
    "inp.dispatchEvent(new Event('change',{bubbles:true}));"
    "'SET len='+inp.value.length}"
)


def find_click(rx, tries=2):
    for _ in range(tries):
        r = ev(RECT_JS.replace("RX", json.dumps(rx)))
        if r.startswith('{'):
            xy = json.loads(r.strip('"'))
            click(xy["x"], xy["y"])
            return True
        time.sleep(2)
    return False


def classify(page_text):
    t = page_text.lower()
    if "then tap" in t and "to verify" in t:
        m = re.search(r"then tap (\d+) to verify", page_text)
        return f"afad:{m.group(1) if m else '?'}"
    if "invalid request" in t:
        return "invalid-request"
    if "two_step_verification" in t or "enter the code" in t:
        return "2sv-code"
    if "log into your meta account" in t:
        return "pw-dialog"
    if "continue" in t and "use another profile" in t:
        return "picker"
    return "other:" + page_text[:60].replace("\n", " ")


def main():
    if sidecar("/session/validate", timeout=40).get("logged_in"):
        print("already-logged-in")
        return 0
    sidecar("/debug/navigate", {"url": "https://www.facebook.com/"}, timeout=90)
    time.sleep(7)
    # consent regenerates until declined once per context
    find_click("decline optional cookies")
    time.sleep(2)
    find_click("^continue$")
    time.sleep(7)
    fill = ev(FILL_JS.replace("PW", env_pw()))
    print(f"fill -> {fill}")
    if "SET" not in fill:
        # consent may have re-popped; decline and retry once
        find_click("decline optional cookies")
        time.sleep(2)
        find_click("^continue$")
        time.sleep(7)
        fill = ev(FILL_JS.replace("PW", env_pw()))
        print(f"fill retry -> {fill}")
    if "SET" not in fill:
        print("landing: no-pw-input " + classify(text()))
        return 3
    find_click("^log ?in$")
    time.sleep(13)
    print("landing: " + classify(text()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
