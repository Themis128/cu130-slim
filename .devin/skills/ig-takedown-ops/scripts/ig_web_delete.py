#!/usr/bin/env python3
"""Delete an IG post through the web UI on the shared bridge (:9223).

Lane: navigate to the post -> post header '...' -> Delete -> confirm.
The IG web surface is Bloks; synthetic clicks can no-op, so every click is
attempted as (a) React-fiber onClick invoke, then (b) real mouse click on
the element's center as fallback.

Requires an ACTIVE session as the post's owner on the bridge — check with
ig_web_switch_bridge.py --account first; non-owner sessions only get the
Report/Unfollow menu (verified 2026-11-30/12-01).

Usage:
  python3 ig_web_delete.py DgYFMD_kddM          # shortcode
  python3 ig_web_delete.py --probe DgYFMD_kddM  # menu dump, no delete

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


def _post(path, payload, timeout=25):
    r = urllib.request.Request(
        BRIDGE + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(r, timeout=timeout) as f:
            return json.load(f)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


def ev(expr):
    return _post("/session/evaluate", {"expression": expr}).get("result")


def click_text(text, scope="document"):
    """Fiber-invoke onClick on the element whose trimmed text matches."""
    leaf = (
        f"[...{scope}.querySelectorAll('span,div[role=button],button')]"
        f".find(e=>(e.textContent||'').trim()==='{text}'&&e.offsetParent)"
    )
    r = ev(INVOKE % leaf)
    if r not in ("closed", "notfound", "nofiber"):
        return r
    coords = ev(
        "(()=>{const e=" + leaf + ";if(!e)return null;"
        "const r=e.getBoundingClientRect();"
        "return {x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)}})()"
    )
    if coords:
        _post("/session/mouse-click", coords)
        return "mouse"
    return r


def click_menu_button():
    """The post header '...' / overflow icon (svg with aria-label 'More options')."""
    return ev(
        """(()=>{
        const b=[...document.querySelectorAll('article div[role=button],article button,[aria-label*="More options"],[aria-label*="more options"]')]
          .find(e=>e.offsetParent);
        if(!b)return 'none';
        const fk=Object.keys(b).find(k=>k.startsWith('__reactFiber'));
        if(fk){let f=b[fk],d=0;while(f&&d<45){for(const pk of['memoizedProps','pendingProps']){const oc=(f[pk]||{}).onClick;if(typeof oc==='function'){try{oc.call(f.stateNode||b,{preventDefault(){},stopPropagation(){},nativeEvent:{},target:b,currentTarget:f.stateNode||b,isDefaultPrevented:()=>false});return'invoked@'+d}catch(e){}}}f=f.return;d++}}
        const r=b.getBoundingClientRect();
        return 'coords:'+Math.round(r.x+r.width/2)+','+Math.round(r.y+r.height/2);
        })()"""
    )


def delete(shortcode):
    nav = _post("/session/navigate", {"url": f"https://www.instagram.com/p/{shortcode}/"}, 40)
    print("nav:", nav.get("status"))
    time.sleep(10)

    r = click_menu_button()
    print("menu:", r)
    if r and r.startswith("coords:"):
        x, y = r.split(":")[1].split(",")
        _post("/session/mouse-click", {"x": int(x), "y": int(y)})
    time.sleep(4)

    menu = ev("([...document.querySelectorAll('[role=dialog]')].find(e=>e.offsetParent)||{innerText:''}).innerText.slice(0,300)")
    print("menu-items:", (menu or "").replace("\n", " | ")[:200])
    if "--probe" in sys.argv:
        return
    if "Delete" not in (menu or ""):
        print("FAIL: no Delete item — wrong owner or post gone")
        return

    print("delete:", click_text("Delete"))
    time.sleep(4)
    # confirm dialog — second Delete button
    print("confirm:", click_text("Delete"))
    time.sleep(6)
    print("after:", (ev("(document.body.innerText||'').slice(0,200)") or "")[:200])
    print("url:", ev("location.href"))


if __name__ == "__main__":
    code = sys.argv[-1] if len(sys.argv) > 1 and not sys.argv[-1].startswith("--") else None
    if not code:
        print(__doc__)
        sys.exit(1)
    delete(code)
