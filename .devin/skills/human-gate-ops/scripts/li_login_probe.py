#!/usr/bin/env python3
"""li_login_probe.py — drive a REAL Chrome (:9229 CDP) through LinkedIn login
to capture the actual challenge page DOM. The sidecar's /login/start hides
the page; this keeps it alive so we can see every option LinkedIn offers
(device approval vs verify-with-SMS vs email PIN) and click them.

Usage:
  li_login_probe.py            # full walk: creds -> challenge -> dump options
  li_login_probe.py --shot     # also save a PNG screenshot to /tmp
Read-only toward the session: does NOT approve anything by itself.
"""
import json, os, sys, time, urllib.parse, urllib.request
import subprocess, websocket

try:
    WSL_HOST_IP = os.environ.get("WSL_HOST_IP") or subprocess.run(
        ["sh", "-c", "ip route | awk '/default/ {print $3; exit}'"],
        capture_output=True, text=True, timeout=5).stdout.strip() \
        or "172.22.144.1"
except Exception:
    WSL_HOST_IP = "172.22.144.1"

BASE = None

def _base():
    global BASE
    if BASE:
        return BASE
    for cand in ["http://" + WSL_HOST_IP + ":9229", "http://localhost:9229",
                 "http://localhost:9222"]:
        try:
            urllib.request.urlopen(cand + "/json/version", timeout=5).read()
            BASE = cand
            return BASE
        except Exception:
            continue
    raise RuntimeError("no CDP endpoint reachable")

def _env():
    d = {}
    for line in open("/home/tbaltzakis/cu130-slim/.env").read().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip().strip('"')
    return d

_envd = _env()
LI_USER = _envd.get("LINKEDIN_USERNAME") or _envd.get("LINKEDIN_EMAIL")
LI_PASS = _envd.get("LINKEDIN_PASSWORD")

_id = [0]
def send(ws, method, params=None):
    _id[0] += 1
    ws.send(json.dumps({"id": _id[0], "method": method, "params": params or {}}))
    deadline = time.time() + 30
    while time.time() < deadline:
        m = json.loads(ws.recv())
        if m.get("id") == _id[0]:
            return m
    raise TimeoutError(method)

def js(ws, expr):
    r = send(ws, "Runtime.evaluate", {"expression": expr, "returnByValue": True,
                                      "awaitPromise": True})
    return r.get("result", {}).get("result", {}).get("value")

def new_tab(url):
    req = urllib.request.Request(_base() + "/json/new?" + urllib.parse.quote(url, safe=""), method="PUT")
    return json.loads(urllib.request.urlopen(req, timeout=10).read())

def main():
    shot = "--shot" in sys.argv
    tab = new_tab("https://www.linkedin.com/login")
    ws = websocket.create_connection(tab["webSocketDebuggerUrl"], timeout=30, suppress_origin=True)
    send(ws, "Page.enable"); send(ws, "Runtime.enable")
    time.sleep(6)
    print("URL:", js(ws, "location.href"))
    print("TITLE:", js(ws, "document.title"))

    # fill creds — LinkedIn login uses #username/#password
    fill = js(ws, f"""
(() => {{
  const u = document.querySelector('input#username, input[name="session_key"], input[type="email"]');
  const p = document.querySelector('input#password, input[name="session_password"], input[type="password"]');
  if (!u || !p) return 'no-inputs';
  const set = (el,v) => {{ el.focus(); el.value=v;
    el.dispatchEvent(new Event('input',{{bubbles:true}}));
    el.dispatchEvent(new Event('change',{{bubbles:true}})); }};
  set(u, {json.dumps(LI_USER)}); set(p, {json.dumps(LI_PASS)});
  const b = document.querySelector('button[type="submit"], button#organic-div-wrapper');
  if (b) {{ b.click(); return 'clicked'; }}
  p.dispatchEvent(new KeyboardEvent('keydown',{{key:'Enter',bubbles:true}}));
  return 'enter';
}})()""")
    print("FILL:", fill)

    # walk challenge stages for up to ~3 min, dumping state each poll
    for i in range(36):
        time.sleep(5)
        url = js(ws, "location.href") or ""
        txt = js(ws, "document.body ? document.body.innerText.slice(0,1500) : ''") or ""
        interesting = any(k in txt.lower() for k in
            ("verify", "approve", "code", "pin", "sms", "security", "checkpoint", "captcha", "sign in"))
        print(f"--- poll {i} url={url[:90]}")
        if interesting or "login" not in url and "checkpoint" in url or i % 6 == 0:
            # dump clickable options
            opts = js(ws, """
(() => Array.from(document.querySelectorAll('a,button,[role=button]'))
  .map(e => (e.innerText||'').trim()).filter(t => t && t.length < 90)
  .slice(0, 40).join(' | '))()""")
            print("OPTS:", (opts or '')[:600])
            print("BODY:", txt[:800].replace(chr(10), ' / '))
        if shot and i == 10:
            r = send(ws, "Page.captureScreenshot", {"format": "png"})
            open("/tmp/li_probe.png", "wb").write(__import__("base64").b64decode(r["result"]["data"]))
        # success?
        if "feed" in url or "checkpoint" not in url and "login" not in url and i > 4:
            pass
    print("FINAL URL:", js(ws, "location.href"))
    ws.close()

if __name__ == "__main__":
    main()
