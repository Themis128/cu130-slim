#!/usr/bin/env python3
"""Delete a Render web service via phone Chrome dashboard CDP.
Usage: render_delete.py <service_id> <service_name> [--dry-run]
"""
import json, re, sys, time, urllib.request
import websocket

DEBUG = "http://localhost:9555"
SID, NAME = sys.argv[1], sys.argv[2]
DRY = "--dry-run" in sys.argv
SETTINGS = f"https://dashboard.render.com/web/{SID}/settings"

def get_tab(substr):
    tabs = json.load(urllib.request.urlopen(DEBUG + "/json"))
    for t in tabs:
        if t.get("type") == "page" and substr in t.get("url", ""):
            return t

class CDP:
    def __init__(self, ws_url):
        self.ws = websocket.create_connection(ws_url, timeout=60, suppress_origin=True)
        self.mid = 0
    def cmd(self, method, params=None):
        self.mid += 1
        self.ws.send(json.dumps({"id": self.mid, "method": method, "params": params or {}}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == self.mid:
                return m
    def js(self, expr):
        r = self.cmd("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
        res = r.get("result", {})
        if res.get("exceptionDetails"): return "EXC: " + json.dumps(res["exceptionDetails"])[:400]
        return res.get("result", {}).get("value")

tab = get_tab("dashboard.render.com")
if not tab:
    print("NO RENDER TAB"); sys.exit(1)
c = CDP(tab["webSocketDebuggerUrl"])
c.cmd("Page.navigate", {"url": SETTINGS})
for _ in range(15):
    time.sleep(3)
    if c.js("[...document.querySelectorAll('button')].some(b=>/delete web service/i.test(b.innerText||''))"):
        break
print("url:", c.js("location.href"))

# find + click Delete Web Service button
r = c.js("""
(() => {
  window.scrollTo(0, document.body.scrollHeight);
  const b = [...document.querySelectorAll('button')].find(x => /delete web service/i.test(x.innerText||''));
  if (!b) return [...document.querySelectorAll('button')].map(x=>(x.innerText||'').trim()).filter(Boolean).slice(-15);
  b.click(); return 'clicked';
})()
""")
print("delete btn:", r)
time.sleep(2)

# read dialog to discover required confirmation text
dlg = c.js("""
(() => {
  const d = document.querySelector('[role=dialog], [role=alertdialog]');
  return d ? d.innerText.slice(0, 800) : 'NO DIALOG';
})()
""")
print("dialog:", dlg)
if DRY or dlg == "NO DIALOG":
    sys.exit(0)

# extract expected phrase like 'delete web service <name>'
lines = [l.strip() for l in dlg.splitlines() if l.strip()]
m = re.search(r"sudo\s+delete\s+web\s+service\s+" + re.escape(NAME), dlg, re.I)
phrase = m.group(0) if m else f"sudo delete web service {NAME}"
print("phrase:", phrase)

fill = c.js(f"""
(() => {{
  const d = document.querySelector('[role=dialog], [role=alertdialog]');
  const inp = d && d.querySelector('input');
  if (!inp) return 'no input';
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
  setter.call(inp, {json.dumps(phrase)});
  inp.dispatchEvent(new Event('input', {{bubbles:true}}));
  inp.dispatchEvent(new Event('change', {{bubbles:true}}));
  return 'filled:' + inp.value;
}})()
""")
print("fill:", fill)
time.sleep(1)

# click confirm (button matching delete, not cancel)
click = c.js("""
(() => {
  const d = document.querySelector('[role=dialog], [role=alertdialog]');
  const bs = [...d.querySelectorAll('button')];
  const b = bs.find(x => /delete/i.test(x.innerText||'') && !/cancel/i.test(x.innerText||''));
  if (!b) return bs.map(x=>(x.innerText||'').trim());
  return {disabled: b.disabled, clicked: (b.click(), true)};
})()
""")
print("confirm:", click)
time.sleep(5)
print("after:", c.js("location.href"))
print("body:", (c.js("document.body.innerText.slice(0,400)") or "")[:400])
