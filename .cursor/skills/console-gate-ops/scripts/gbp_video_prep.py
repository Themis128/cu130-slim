#!/usr/bin/env python3
"""gbp_video_prep.py — drive the phone's Chrome to the Google Business
Profile video-verification step so the ONLY remaining action is the owner
physically filming the required footage live.

GBP video verification rules (support.google.com/business/answer/14271705):
  - recorded AND uploaded live from a mobile device through the Business
    Profile — pre-recorded/offline video is rejected
  - unedited, >=30s, no breaks; no faces of other people, no sensitive info
  - cloudless.gr is a service-area/hybrid profile: video must show the
    business location context + proof the business exists + proof of
    management (equipment, documents, workspace)

This script gets the wizard to the camera-ready state; the owner then taps
record and films. It never attempts to bypass the camera.

Usage:
  gbp_video_prep.py            # open locations -> business -> verify -> video step
  gbp_video_prep.py --status   # report current wizard step only

Requires the phone-web-auth-ops phone_cdp.py lane (adb forward
chrome_devtools_remote). See ~/.config/devin/skills/gbp-phone-manager
for the full GBP drive notes — this is the video-step subset.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PHONE_CDP = Path(__file__).resolve().parents[2] / "phone-web-auth-ops" / "scripts" / "phone_cdp.py"
LOCATIONS_URL = "https://business.google.com/locations"


def cdp(*args: str) -> str:
    out = subprocess.run(
        [sys.executable, str(PHONE_CDP), *args],
        capture_output=True, text=True, timeout=60)
    return (out.stdout + out.stderr).strip()


def eval_js(expr: str, url_substr: str = "") -> str:
    return cdp("eval", url_substr, expr)


def status() -> int:
    tabs = cdp("tabs")
    gbp = [t for t in tabs.splitlines() if "google" in t and
           ("business" in t or "search" in t or "local" in t)]
    print("GBP-ish tabs:")
    print("\n".join(gbp) if gbp else "  (none — run without --status)")
    for t in gbp[:1]:
        sub = t.split()[0][:60] if t else ""
        body = eval_js(
            "document.body ? document.body.innerText.slice(0,800) : ''", sub)
        print("--- page text ---")
        print(body[:800])
    return 0


def main() -> int:
    if "--status" in sys.argv:
        return status()

    print("[*] opening GBP locations on phone Chrome…")
    print(cdp("open", LOCATIONS_URL)[-300:])

    # Click the Cloudless.gr business row -> SERP-embedded verify wizard.
    clicked = eval_js(
        "(()=>{const els=[...document.querySelectorAll('a,div[role=link],tr,td')];"
        "const el=els.find(e=>/cloudless/i.test(e.innerText||''));"
        "if(!el) return 'NOROW';"
        "el.click(); return 'CLICKED'})()",
        "business.google.com")
    print("[*] business row:", clicked)
    if "NOROW" in clicked:
        print("[!] Cloudless.gr row not found — is the Google session on "
              "the phone still signed in? Check tabs manually.")
        return 1

    print("[*] waiting for verify wizard…")
    import time
    time.sleep(8)

    # Find 'Get verified' / 'Verify' CTA and click it.
    cta = eval_js(
        "(()=>{const els=[...document.querySelectorAll('a,button,div[role=button]')];"
        "const el=els.find(e=>/get verified|verify now|start verification/i"
        ".test(e.innerText||''));"
        "if(!el) return 'NOCTA'; el.click(); return 'CLICKED'})()",
        "google.com")
    print("[*] verify CTA:", cta)
    time.sleep(6)

    # Wizard iframe: query inside the same-origin verify iframe and click
    # through to the video option if a method chooser appears.
    step = eval_js(
        "(()=>{const f=[...document.querySelectorAll('iframe')]"
        ".find(f=>/verify|local\\/business/.test(f.src||''));"
        "const d=f?f.contentDocument:document;"
        "const t=d.body?d.body.innerText.slice(0,600):'(no iframe body)';"
        "return t})()", "google.com")
    print("--- wizard text ---")
    print(step[:600])

    vid = eval_js(
        "(()=>{const f=[...document.querySelectorAll('iframe')]"
        ".find(f=>/verify|local\\/business/.test(f.src||''));"
        "const d=f?f.contentDocument:document;"
        "const els=[...(d.querySelectorAll('div[role=button],button,a,[role=radio],label')||[])];"
        "const el=els.find(e=>/video/i.test(e.innerText||''));"
        "if(!el) return 'NOVIDEO'; el.click(); return 'CLICKED'})()",
        "google.com")
    print("[*] video option:", vid)

    print("""
DONE — hand off to owner:
  1. Tap Record on the phone and film LIVE (>=30s, unedited):
     street/building context -> storefront/equipment/workspace ->
     business name visible -> proof of management (device, documents).
  2. No other people's faces, no sensitive numbers on camera.
  3. Upload straight from the wizard — pre-recorded video is rejected.
""")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
