#!/usr/bin/env python3
"""li_phone_cdp.py — LinkedIn login on the PHONE's real Chrome via CDP.

Channel: `adb forward tcp:9333 localabstract:chrome_devtools_remote` exposes
the phone's Chrome DevTools protocol — real Android device, mobile IP, real
Chrome fingerprint. Best possible reCAPTCHA score.

IMPORTANT: existing background tabs are FROZEN (Memory Saver) — their CDP
targets stall on any command. This driver therefore uses the BROWSER-level
websocket: Target.createTarget -> attachToTarget(flatten) -> sessionId
commands. The fresh target stays responsive.

Flow: ensure adb forward -> create target -> navigate linkedin.com/login ->
fill creds -> submit -> poll stage -> report.

Usage:
  li_phone_cdp.py           # one full attempt, prints stage JSON
"""
import json, re, subprocess, sys, time, urllib.request
import websocket

LOCAL_PORT = 9333
CDP = f"http://localhost:{LOCAL_PORT}"
LOGIN_URL = "https://www.linkedin.com/login"

def sh(*a, timeout=15):
    return subprocess.run(list(a), capture_output=True, text=True,
                          timeout=timeout).stdout

def find_device():
    out = sh("adb", "devices")
    for ln in out.splitlines()[1:]:
        p = ln.split()
        if len(p) == 2 and p[1] == "device" and "emulator" not in p[0]:
            return p[0]
    return None

def ensure_forward(dev):
    sh("adb", "-s", dev, "forward", f"tcp:{LOCAL_PORT}",
       "localabstract:chrome_devtools_remote")
    for _ in range(10):
        try:
            urllib.request.urlopen(CDP + "/json/version", timeout=4).read()
            return True
        except Exception:
            time.sleep(1)
    return False

def _env():
    d = {}
    for line in open("/home/tbaltzakis/cu130-slim/.env"):
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip().strip('"')
    return d

E = _env()
LI_USER = E.get("LINKEDIN_USERNAME") or E.get("LINKEDIN_EMAIL")
LI_PASS = E.get("LINKEDIN_PASSWORD")

class CDPSession:
    def __init__(self):
        ver = json.loads(urllib.request.urlopen(
            CDP + "/json/version", timeout=8).read())
        self.ws = websocket.create_connection(
            ver["webSocketDebuggerUrl"], timeout=20, suppress_origin=True)
        self.ws.settimeout(25)
        self._id = 0
        self.sid = None

    def call(self, method, params=None, timeout=25):
        self._id += 1
        i = self._id
        m = {"id": i, "method": method, "params": params or {}}
        if self.sid and not method.startswith(("Target.", "Browser.")) \
                and method != "Network.getAllCookies":
            m["sessionId"] = self.sid
        self.ws.send(json.dumps(m))
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = json.loads(self.ws.recv())
            if r.get("id") == i:
                return r
        raise TimeoutError(method)

    def js(self, expr, timeout=25):
        r = self.call("Runtime.evaluate",
                      {"expression": expr, "returnByValue": True,
                       "awaitPromise": True}, timeout=timeout)
        res = r.get("result", {})
        if "exceptionDetails" in res:
            return {"__error__": str(res["exceptionDetails"])[:300]}
        return res.get("result", {}).get("value")

def page_state(c):
    return {
        "url": c.js("location.href") or "",
        "text": (c.js("document.body ? document.body.innerText.slice(0,2000) : ''") or ""),
    }

def classify(url, text):
    low = (url + " " + text).lower()
    if "feed" in url or "/feed" in low:
        return "feed_logged_in"
    if re.search(r"enter the code|verification code|doğrulama|pin|one-time", low):
        return "pin_entry"
    if re.search(r"quick security check|güvenlik|security check|recaptcha|captcha", low):
        return "security_check"
    if re.search(r"yes, it'?s me|onayla|approve|doğrula|was this you|bu sen misin", low):
        return "approval_prompt"
    if re.search(r"checkpoint|challenge", low):
        return "checkpoint"
    if "login" in url or re.search(r"sign in|log in|password", low):
        return "login_form"
    return "unknown"

def fill_login(c):
    return c.js(f"""
(() => {{
  const set=(el,v)=>{{el.focus();el.value=v;
    el.dispatchEvent(new Event('input',{{bubbles:true}}));
    el.dispatchEvent(new Event('change',{{bubbles:true}}));}};
  const u=document.querySelector('input#username,input[name="session_key"],input[type="email"],input[name="email"]');
  const p=document.querySelector('input#password,input[name="session_password"],input[type="password"]');
  if(!u||!p) return 'no-inputs:'+!!u+','+!!p;
  set(u,{json.dumps(LI_USER)}); set(p,{json.dumps(LI_PASS)});
  const b=document.querySelector('button[type="submit"],button#organic-div-wrapper,button.artdeco-button--primary');
  if(b){{b.click();return 'clicked';}}
  p.dispatchEvent(new KeyboardEvent('keydown',{{key:'Enter',bubbles:true}}));
  return 'enter';
}})()""")

def main():
    dev = find_device()
    if not dev:
        print(json.dumps({"stage": "no_adb_device"})); return
    if not ensure_forward(dev):
        print(json.dumps({"stage": "cdp_unreachable"})); return
    print("device:", dev, "cdp: ok", flush=True)

    c = CDPSession()
    # fresh target — existing tabs are frozen and stall commands
    r = c.call("Target.createTarget",
               {"url": LOGIN_URL, "newWindow": False, "background": False})
    tid = r.get("result", {}).get("targetId")
    if not tid:
        print(json.dumps({"stage": "create_target_failed", "resp": str(r)[:200]})); return
    r = c.call("Target.attachToTarget", {"targetId": tid, "flatten": True})
    c.sid = r.get("result", {}).get("sessionId")
    if not c.sid:
        print(json.dumps({"stage": "attach_failed", "resp": str(r)[:200]})); return
    c.call("Page.enable"); c.call("Runtime.enable")
    time.sleep(8)  # let login page + recaptcha settle
    st = page_state(c)
    stage = classify(st["url"], st["text"])
    print("initial:", stage, st["url"][:80], flush=True)

    if stage in ("login_form", "unknown"):
        print("fill:", fill_login(c), flush=True)
        time.sleep(6)

    deadline = time.time() + 210
    last = ""
    while time.time() < deadline:
        time.sleep(6)
        st = page_state(c)
        stage = classify(st["url"], st["text"])
        if stage != last:
            print(f"stage={stage} url={st['url'][:90]}", flush=True)
            print("  text:", st["text"][:300].replace("\n", " / "), flush=True)
            last = stage
        if stage in ("feed_logged_in", "pin_entry", "security_check",
                     "approval_prompt", "checkpoint"):
            break

    if stage == "feed_logged_in":
        cookies = c.call("Network.getAllCookies", timeout=15)
        cl = cookies.get("result", {}).get("cookies", [])
        li = sorted({x["name"] for x in cl if "linkedin" in (x.get("domain") or "")})
        print("LI_COOKIES:", ",".join(li), flush=True)
        print("HAS_LI_AT:", any(x["name"] == "li_at" for x in cl), flush=True)
    else:
        c.call("Target.closeTarget", {"targetId": tid})

    print(json.dumps({"final_stage": stage, "url": st["url"]}))
    c.ws.close()

if __name__ == "__main__":
    main()
