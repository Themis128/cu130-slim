#!/usr/bin/env python3
"""fb_identify_probe.py — sweep candidate identifiers through
facebook.com/login/identify in FRESH incognito CDP contexts.

A MATCH redirects to /recover/initiate (and may reveal the account's
display name + masked contact); NO-ACCOUNT stays on identify with the
"isn't connected to an account" error. Each candidate gets its own
browser context so recovery state never bleeds between probes.

Usage:
  python3 fb_identify_probe.py [--base http://192.168.96.1:9229]
                               [--ident a@b.com c@d.com ...]
                               [--keep]        # don't dispose contexts
"""
from __future__ import annotations

import argparse
import sys
import time

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from cdp_ctx import Page, attach_existing, browser_ws, create_incognito, dispose_context
import json
import urllib.request

IDENTIFY = "https://www.facebook.com/login/identify"

FILL_JS = """
(()=>{
  const i=document.querySelector('input[name=email],input[type=text],input[type=email]');
  if(!i) return 'NOFIELD';
  const set=Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value').set;
  set.call(i,'IDENT'); i.dispatchEvent(new Event('input',{bubbles:true}));
  return 'ok';
})()
"""

CLICK_JS = """
(()=>{
  const b=[...document.querySelectorAll('div[role=button],button,input[type=submit]')]
    .find(x=>/search|find|next|continue/i.test((x.innerText||x.value||'')));
  if(b){b.click();return 'clicked'} return 'nobtn';
})()
"""


def classify(page: Page) -> tuple[str, str]:
    url = page.ev("location.href") or ""
    body = page.body_text(3000) or ""
    low = body.lower()
    if "recover" in url:
        verdict = "MATCH->recover"
    elif any(k in low for k in ("no account", "isn't connected", "isn’t connected",
                                "can't find", "couldn't find")):
        verdict = "NO-ACCOUNT"
    elif "something went wrong" in low or "try again" in low:
        verdict = "ERROR"
    else:
        verdict = "?"
    # masked contact + account display name if shown
    masked = [l.strip() for l in body.splitlines()
              if "@" in l and "*" in l][:3]
    name_lines = [l.strip() for l in body.splitlines()
                  if l.strip() and "@" not in l][:12]
    return verdict, url, masked, name_lines


def probe_one(base: str, ident: str, keep: bool) -> dict:
    ctx, tid, page = create_incognito(base, IDENTIFY)
    try:
        page.send("Page.enable")
        page.navigate(IDENTIFY, wait=7)
        f = page.ev(FILL_JS.replace("IDENT", ident))
        time.sleep(1)
        page.ev(CLICK_JS)
        time.sleep(9)
        verdict, url, masked, names = classify(page)
        return {"ident": ident, "verdict": verdict, "url": url[:80],
                "masked": masked, "names": names, "ctx": ctx, "tid": tid}
    finally:
        page.close()
        if not keep:
            dispose_context(base, ctx)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://192.168.96.1:9229")
    ap.add_argument("--ident", nargs="+", required=True)
    ap.add_argument("--keep", action="store_true",
                    help="keep incognito contexts alive (prints ctx/tid)")
    args = ap.parse_args()
    for ident in args.ident:
        try:
            r = probe_one(args.base, ident, args.keep)
        except Exception as e:
            print(f"===== {ident} => EXC {e}")
            continue
        print(f"===== {ident} => {r['verdict']} | {r['url']}")
        for m in r["masked"]:
            print("   masked>", m[:120])
        if r["verdict"].startswith("MATCH"):
            for n in r["names"][:8]:
                print("   page>", n[:120])
        if args.keep:
            print(f"   ctx={r['ctx']} tid={r['tid']}  (attach later / dispose when done)")
        sys.stdout.flush()
        time.sleep(3)  # gentle pacing — identify rate-limits fast


if __name__ == "__main__":
    main()
