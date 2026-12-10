#!/usr/bin/env python3
"""gbp_verify_options.py — enumerate EVERY verification method Google
Business Profile offers for cloudless.gr, not just the UI default.

Why this exists: the Nov-25 wizard check found video-only, but Google's
My Business Verifications API exposes fetchVerificationOptions which can
return EMAIL / SMS / PHONE_CALL / ADDRESS / AUTO / TRUSTED_PARTNER /
OFFLINE_VIDEO. The web wizard sometimes hides non-video methods behind
account state — the API (or the page's own internal call) is authoritative.

Lanes, in order:
  1. `api`    — direct mybusinessverifications.googleapis.com call IF a
     business.manage token ever lands in .env (GBP_ACCESS_TOKEN).
  2. `drive`  — phone-Chrome CDP: open the verify wizard, dump every
     offered method (DOM + iframe), and opportunistically replay the
     page's own verification-options RPC in-page.
  3. Report   — if only OFFLINE_VIDEO remains, print the exact human
     action; if EMAIL/SMS appears, select it and hand the PIN to the
     existing lanes (mail-code-fetch for email, ADB SMS for SMS/phone).

Verification rules unchanged (support.google.com/business/answer/14271705):
video must be filmed LIVE on the phone at the business — never fake it.

Usage:
  gbp_verify_options.py            # full probe
  gbp_verify_options.py --status   # wizard step only
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

REPO = Path.home() / "cu130-slim"
PHONE_CDP = (Path.home() / "galaxy-s22-toolkit" / "tools" / "phone_cdp.py")
ENV = REPO / ".env"
API = "https://mybusinessverifications.googleapis.com/v1"
LOC_URL = "https://business.google.com/locations"


def env_val(key: str) -> str:
    try:
        for line in ENV.read_text().splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return os.environ.get(key, "")


def cdp(*args: str) -> str:
    try:
        out = subprocess.run([sys.executable, str(PHONE_CDP), *args],
                             capture_output=True, text=True, timeout=90)
        return (out.stdout + out.stderr).strip()
    except subprocess.TimeoutExpired:
        return "__TIMEOUT__"


def api_probe() -> int:
    tok = env_val("GBP_ACCESS_TOKEN")
    loc = env_val("GBP_LOCATION_NAME") or env_val("GBP_LOCATION_ID")
    if not (tok and loc):
        print("api lane: no GBP_ACCESS_TOKEN/GBP_LOCATION_NAME in .env — skip")
        return 1
    name = loc if loc.startswith("locations/") else f"locations/{loc}"
    req = urllib.request.Request(
        f"{API}/{name}:fetchVerificationOptions",
        data=json.dumps({"languageCode": "en"}).encode(),
        headers={"Authorization": f"Bearer {tok}",
                 "Content-Type": "application/json"}, method="POST")
    try:
        r = json.loads(urllib.request.urlopen(req, timeout=20).read())
    except urllib.error.HTTPError as e:
        print("api lane HTTP", e.code, e.read()[:300])
        return 1
    opts = [o.get("verificationMethod") for o in r.get("options", [])]
    print("API verification options:", opts)
    return 0 if opts else 1


WIZARD_ENUM_JS = """(() => {
  const out = {url: location.href, methods: [], text: ''};
  // walk same-origin iframes too (wizard lives in google.com/local iframe)
  const docs = [document];
  for (const f of document.querySelectorAll('iframe')) {
    try { if (f.contentDocument) docs.push(f.contentDocument); } catch(e){}
  }
  for (const d of docs) {
    out.text += (d.body ? d.body.innerText : '') + '\\n';
    for (const el of d.querySelectorAll(
        '[role="radio"], [role="option"], input[type="radio"], li, ' +
        'div[aria-checked], button')) {
      const t = (el.innerText || el.getAttribute('aria-label') || '')
        .trim().slice(0, 120);
      if (t && /verif|video|email|e-mail|sms|text|phone|call|postcard|mail|address/i.test(t))
        out.methods.push(t);
    }
  }
  out.methods = [...new Set(out.methods)].slice(0, 40);
  return out;
})()"""


def status() -> int:
    tabs = cdp("targets")
    gbp = [t for t in tabs.splitlines() if "google" in t and
           ("business" in t or "search" in t or "local" in t)]
    print("GBP-ish tabs:", "\n".join(gbp) if gbp else "(none)")
    return 0


def drive() -> int:
    snap = Path.home() / ".local/state/gbp-verify-options.json"
    snap.parent.mkdir(parents=True, exist_ok=True)
    api_probe()
    cdp("open", LOC_URL)
    import time; time.sleep(6)
    # eval matches on URL substring — prefer the business tab, fall back
    # to the SERP-embedded wizard surface.
    r = ""
    for substr in ("business.google.com", "google.com/search"):
        r = cdp("eval", WIZARD_ENUM_JS, substr)
        if r and len(r) > 40 and "Traceback" not in r and "SystemExit" not in r:
            break
    if not r or len(r) < 40:
        print("no GBP tab after open — phone Chrome may be on login wall")
        return 1
    print("--- locations dump ---")
    print(r[:1500])

    # Open the verify wizard: click the business ROW first (navigates to
    # the SERP-embedded surface per gbp-phone-manager notes), then
    # "Get verified". Final dump is URL-agnostic (first page target).
    REAL_CLICK = ("const realClick=(el)=>{['pointerdown','mousedown',"
                  "'pointerup','mouseup','click'].forEach(t=>el."
                  "dispatchEvent(new MouseEvent(t,{bubbles:true,"
                  "cancelable:true,view:window})));};")
    CLICK_ROW_JS = """(() => {""" + REAL_CLICK + """
      for(const f of [document, ...[...document.querySelectorAll('iframe')]
          .map(x=>{try{return x.contentDocument}catch(e){return null}})
          .filter(Boolean)]){
        for(const el of f.querySelectorAll('a,[role="link"],td,div')){
          const t=(el.innerText||'').trim();
          if(t.indexOf('Cloudless.gr')===0){realClick(el);
            return 'row-clicked';}}
      } return 'row-not-found';})()"""
    CLICK_VERIFY_JS = """(() => {""" + REAL_CLICK + """
      const docs=[document,...[...document.querySelectorAll('iframe')]
        .map(x=>{try{return x.contentDocument}catch(e){return null}})
        .filter(Boolean)];
      for(const d of docs){for(const el of d.querySelectorAll(
          'a,div[role="button"],button,span')){
        const t=(el.innerText||'').trim();
        if(/^get verified$/i.test(t)){realClick(el);
          return 'verify-clicked';}}}
      return 'verify-not-found';})()"""
    import time as _t
    # one shot on the business tab — the clicks navigate it to the SERP
    # surface, so further substr attempts just hit a navigating page.
    print("row click:", cdp("eval", CLICK_ROW_JS,
                            "business.google.com"))
    _t.sleep(6)
    print("verify click:", cdp("eval", CLICK_VERIFY_JS,
                              "business.google.com"))
    _t.sleep(10)
    # pick the tab the clicks navigated to — NEVER "" (first page can be
    # an unrelated LinkedIn/login tab, verified in battle test).
    best = ""
    # "google.com/search?" (with ?) — bare "google.com/search" also
    # matches search.google.com/search-console (battle-tested bug)
    for cand in ("google.com/search?", "google.com/local",
                 "business.google.com"):
        tl = cdp("targets")
        if cand in tl:
            best = cand
            break
    if not best:
        tl = cdp("targets")
        if "google.com" in tl:
            best = "google.com"
    print("dump target:", best or "(none — locations page)")
    r = cdp("eval", WIZARD_ENUM_JS, best) if best else ""
    print("\n--- wizard/options dump ---")
    print(r[:4000])
    # classify offered methods — search ONLY the parsed methods list
    # (raw page text false-positives on e.g. gmail.com addresses)
    mm = re.search(r"'methods':\s*\[(.*?)\]", r, re.S)
    methods_blob = mm.group(1) if mm else ""
    low = methods_blob.lower()
    offered = {m: bool(re.search(r"\b" + m + r"\b", low)) for m in
               ("video", "e-mail", "email", "sms", "text message",
                "phone", "call", "postcard", "mail")}
    print("\nmethod surface:", {k: v for k, v in offered.items() if v})
    # inconclusive when the wizard never rendered any method surface
    if not any(offered.values()):
        print("INCONCLUSIVE — wizard options did not render; "
              "re-run or drive manually via gbp_video_prep.py")
        snap.write_text(json.dumps({"ts": __import__("time").time(),
                                    "raw": r[:8000]}, indent=1))
        return 1
    non_video = [m for m in ("e-mail", "email", "sms", "phone",
                             "call", "postcard", "mail")
                 if offered.get(m)]
    if non_video:
        print("NON-VIDEO METHOD AVAILABLE:", non_video,
              "— drive selection next (PIN via mail-code-fetch / ADB SMS)")
    else:
        print("video-only confirmed — remaining human action: film >=30s "
              "LIVE on the phone at the business and upload in the wizard "
              "(gbp_video_prep.py reaches the camera step).")
    snap.write_text(json.dumps({"ts": __import__("time").time(),
                                "raw": r[:8000]}, indent=1))
    print("snapshot ->", snap)
    return 0


if __name__ == "__main__":
    if "--status" in sys.argv:
        sys.exit(status())
    sys.exit(drive())
