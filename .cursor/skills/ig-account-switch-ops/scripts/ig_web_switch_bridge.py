#!/usr/bin/env python3
"""Switch the ACTIVE IG profile on the shared bridge (browser-novnc :9223).

Bridge port of ig_web_switch.py (which targets CDP :9229). Same mechanics:
More menu -> "Switch accounts" -> target row. Bloks menu items have no
<a>/<button> ancestor, so clicks are delivered by climbing the React fiber
and invoking the nearest onClick in memoizedProps/pendingProps.

NOTE (verified 2026-12-01): after invoking the menu onClick, the Settings
dialog can open even when the leaf reports 'nofiber' — always re-check for
the dialog instead of trusting the invoke result.

Usage:
  python3 ig_web_switch_bridge.py --to cloudless.gr
  python3 ig_web_switch_bridge.py --account      # print active profile
  python3 ig_web_switch_bridge.py --list         # dump switcher dialog rows

Env: BRIDGE (default http://localhost:9223)
"""
import json
import os
import sys
import time
import urllib.request

BRIDGE = os.environ.get("BRIDGE", "http://localhost:9223")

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


def _post(path, payload, timeout=25):
    r = urllib.request.Request(
        BRIDGE + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-Platform": "instagram"},
    )
    try:
        with urllib.request.urlopen(r, timeout=timeout) as f:
            return json.load(f)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


def ev(expr):
    return _post("/session/evaluate", {"expression": expr}).get("result")


def active_profile():
    return ev(
        """(()=>{const a=[...document.querySelectorAll('a')].find(
        x=>/profile/i.test(x.innerText||'')&&/^\\/[a-z0-9_.]+\\/?$/.test(x.getAttribute('href')||''));
        return a?a.getAttribute('href').replace(/\\//g,''):null})()"""
    ) or ev(
        """Array.from(document.querySelectorAll('a')).map(a=>a.getAttribute('href'))
        .filter(h=>h&&/^\\/[a-z0-9_.]+\\/?$/.test(h)).slice(0,6).join(',')"""
    )


def click_text_in_dialog(text):
    leaf = (
        "[...document.querySelectorAll('[role=dialog] span, [role=alertdialog] span')]"
        f".find(e=>(e.textContent||'').trim()==='{text}'&&e.offsetParent)"
    )
    return ev(INVOKE % leaf)


def switch(target):
    if not ev(f"!!({SWITCH_SPAN})"):
        print("more:", ev(MENU_JS))
        time.sleep(3)
    if not ev(f"!!({SWITCH_SPAN})"):
        print("FAIL: Switch accounts item not found")
        return False
    r = ev(INVOKE % SWITCH_SPAN)
    print("switch-invoke:", r)
    time.sleep(4)
    if not ev(f"!!({DIALOG})"):
        print("FAIL: switcher dialog did not open")
        return False
    r = click_text_in_dialog(target)
    print("row-invoke:", r)
    if r in ("closed", "notfound", "nofiber"):
        # Bloks rows sometimes bind onClick on the innermost div only;
        # fall back to a real mouse click on the row's center.
        coords = ev(
            "(()=>{const e=[...document.querySelectorAll('[role=dialog] span')]"
            f".find(s=>(s.textContent||'').trim()==='{target}'&&s.offsetParent);"
            "if(!e)return null;const r=e.getBoundingClientRect();"
            "return {x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)}})()"
        )
        if coords:
            print("mouse-click:", _post("/session/mouse-click", coords))
        else:
            print("FAIL: target row not found in dialog")
            return False
    time.sleep(6)
    cur = active_profile()
    print("active:", cur)
    return cur == target


def main():
    if "--account" in sys.argv:
        print("active:", active_profile())
        return
    if "--list" in sys.argv:
        if not ev(f"!!({SWITCH_SPAN})"):
            print("more:", ev(MENU_JS)); time.sleep(3)
        print("switch-invoke:", ev(INVOKE % SWITCH_SPAN)); time.sleep(4)
        print(ev("([...document.querySelectorAll('[role=dialog]')].find(e=>e.offsetParent)||{innerText:'none'}).innerText"))
        return
    target = "cloudless.gr"
    if "--to" in sys.argv:
        target = sys.argv[sys.argv.index("--to") + 1]
    ok = switch(target)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
