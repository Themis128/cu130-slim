#!/usr/bin/env python3
"""ig_web_switch.py — switch the active Instagram profile on instagram.com web.

IG web (Meta Account era) keeps ONE active profile per browser, but the
"More → Switch accounts" dialog lists every IG profile on the Meta Account
(e.g. cloudless.gr + t_baltzakis) plus "Log into an Existing Account".

Bloks gotcha: menu items have no <a>/<button> ancestor and synthetic mouse
events don't fire their React handlers. What works: climb the React fiber
from the leaf text node and invoke the nearest `onClick` in
memoizedProps/pendingProps (found ~25 ancestors up).

Prereq: CDP Chrome reachable (default http://192.168.96.1:9229, override
with --cdp). The tab must be on an instagram.com page with a live session.

Usage:
  python3 ig_web_switch.py --cdp http://192.168.96.1:9229 --to cloudless.gr
  python3 ig_web_switch.py --cdp http://192.168.96.1:9229 --to t_baltzakis
  python3 ig_web_switch.py --cdp http://192.168.96.1:9229 --list   # show dialog only
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request

import websocket

CDP = "http://192.168.96.1:9229"
_mid = [0]
_ws = [None]


def _pick():
    tabs = json.loads(urllib.request.urlopen(CDP + "/json", timeout=10).read())
    pgs = [t for t in tabs if t.get("type") == "page"]
    ig = [t for t in pgs if "instagram.com" in t.get("url", "")]
    return (ig or pgs)[0]


def _conn():
    t = _pick()
    _ws[0] = websocket.create_connection(t["webSocketDebuggerUrl"], timeout=25,
                                         suppress_origin=True)
    return t


def call(method, params=None, tries=3):
    for a in range(tries):
        try:
            if _ws[0] is None:
                _conn()
            _mid[0] += 1
            _ws[0].send(json.dumps({"id": _mid[0], "method": method,
                                    "params": params or {}}))
            while True:
                r = json.loads(_ws[0].recv())
                if r.get("id") == _mid[0]:
                    return r.get("result", {})
        except Exception:
            _ws[0] = None
            if a == tries - 1:
                raise
            time.sleep(1)


def ev(expr):
    r = call("Runtime.evaluate", {"expression": expr, "returnByValue": True})
    res = r.get("result", {})
    return res.get("value", json.dumps(r)[:400])


INVOKE = """(()=>{
  const leaf=%s;
  if(!leaf)return 'closed';
  const fk=Object.keys(leaf).find(k=>k.startsWith('__reactFiber'));
  if(!fk)return 'nofiber';
  let f=leaf[fk],depth=0;
  while(f&&depth<45){
    for(const pk of ['memoizedProps','pendingProps']){
      const oc=(f[pk]||{}).onClick;
      if(typeof oc==='function'){
        try{oc.call(f.stateNode||leaf,{preventDefault(){},stopPropagation(){},nativeEvent:{},target:leaf,currentTarget:f.stateNode||leaf,isDefaultPrevented:()=>false});return 'invoked@'+depth;}catch(e){return 'threw:'+e.message+'@'+depth;}
      }
    }
    f=f.return;depth++;
  }
  return 'notfound';
})()"""

MENU_JS = """(()=>{const a=[...document.querySelectorAll('a')].find(x=>x.getAttribute('href')==='#'&&(x.textContent||'').includes('Settings'));if(!a)return 'no-anchor';a.click();return 'ok'})()"""
SWITCH_SPAN = "[...document.querySelectorAll('span')].find(e=>(e.textContent||'').trim()==='Switch accounts'&&e.offsetParent)"
DIALOG = "[...document.querySelectorAll('[role=dialog],[role=alertdialog]')].find(e=>e.offsetParent&&(e.innerText||'').includes('Switch accounts'))"


def open_switcher():
    if not ev(f"!!({SWITCH_SPAN})"):
        print("more:", ev(MENU_JS))
        time.sleep(2)
    if not ev(f"!!({SWITCH_SPAN})"):
        raise RuntimeError("More menu / Switch accounts item not found")
    print("switch:", ev(INVOKE % SWITCH_SPAN))
    time.sleep(3)
    if not ev(f"!!({DIALOG})"):
        raise RuntimeError("switcher dialog did not open")


def main():
    global CDP
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", default=CDP)
    ap.add_argument("--to", help="profile username to switch to")
    ap.add_argument("--list", action="store_true", help="just open dialog and print contents")
    args = ap.parse_args()
    CDP = args.cdp

    # ensure we are on an instagram.com page
    if "instagram.com" not in _pick().get("url", ""):
        call("Page.enable", {})
        call("Page.navigate", {"url": "https://www.instagram.com/"})
        time.sleep(5)
        _ws[0] = None

    open_switcher()
    dlg = ev(f"(()=>{{const d={DIALOG};return d?d.innerText:'none'}})()")
    print("dialog:\n" + str(dlg))
    if args.list or not args.to:
        return

    leaf = (f"(()=>{{const d={DIALOG};if(!d)return null;"
            f"return [...d.querySelectorAll('*')].find(e=>e.children.length===0"
            f"&&(e.textContent||'').trim()==='{args.to}');}})()")
    print("pick:", ev(INVOKE % leaf))
    time.sleep(6)
    print("url:", _pick()["url"])


if __name__ == "__main__":
    sys.exit(main())
