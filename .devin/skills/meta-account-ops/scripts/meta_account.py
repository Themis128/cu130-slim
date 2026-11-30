#!/usr/bin/env python3
"""meta_account.py — Meta Account ops for SocialAuto (Gmail Meta Account).

Verified live 2026-11-30. Commands:

  profiles          — enumerate Meta Account profiles via the phone's IG app
                      (Options -> Meta Account -> Manage account). ADB required.
  bridge-status     — engagement-browser :9223 current session/page state
  bridge-login <u>  — drive the shared bridge IG login: profile picker ->
                      "Use another profile" (mouse-click — Bloks ignores
                      /session/click AND JS .click()) -> fill form -> submit.
                      Password comes from .env INSTAGRAM_PASSWORD — never
                      printed.
  fb-sidecar-status — facebook-browser-sidecar :9226 current page text
                      (the "Log into your Meta Account" gate lives here).
  approve-scan      — scan bridge + FB sidecar pages for a pending
                      "Was this you?" / "Check your notifications" gate
                      and report what the page actually shows.

Secrets: reads INSTAGRAM_PASSWORD from the repo .env (mirror of the
social_secrets store). Values are never echoed.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BRIDGE = "http://localhost:9223"
FBS = "http://localhost:9226"
ADB_SERIAL = "100.84.31.85:37243"  # rotates — pass --device to override
REPO = Path(__file__).resolve().parents[4]
DUMP = "/sdcard/_ui.xml"


def _post(base: str, path: str, payload: dict, timeout: int = 20) -> dict:
    req = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        return json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    except Exception as e:
        return {"status": "error", "error": str(e)}


def _get(base: str, path: str, timeout: int = 10) -> dict:
    try:
        return json.loads(urllib.request.urlopen(base + path, timeout=timeout).read())
    except Exception as e:
        return {"status": "error", "error": str(e)}


def _eval(text_slice: int = 500) -> dict:
    r = _post(
        BRIDGE,
        "/session/evaluate",
        {
            "expression": "JSON.stringify({url:location.href.slice(0,90),"
            "inputs:[...document.querySelectorAll('input')].map(i=>i.name||i.type),"
            f"text:document.body.innerText.slice(0,{text_slice})}})"
        },
    )
    res = r.get("result")
    if isinstance(res, str):
        try:
            return json.loads(res)
        except Exception:
            return {"raw": res}
    return r


def _env(key: str) -> str:
    for env in (REPO / ".env",):
        for line in env.read_text().splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip()
    raise SystemExit(f"{key} not found in {env}")


def _rect_of(text: str) -> dict | None:
    """Center coords of any (leaf) element whose visible text equals `text`."""
    r = _post(
        BRIDGE,
        "/session/evaluate",
        {
            "expression": "(()=>{const e=[...document.querySelectorAll('*')].find("
            "e=>e.children.length===0&&e.innerText&&"
            f"e.innerText.trim()==={json.dumps(text)});"
            "if(!e)return null;const r=e.getBoundingClientRect();"
            "return {x:r.left+r.width/2,y:r.top+r.height/2}})()"
        },
    )
    res = r.get("result")
    if isinstance(res, dict):
        return res
    if isinstance(res, str) and res != "null":
        return json.loads(res)
    return None


def _adb(*args: str) -> str:
    out = subprocess.run(
        ["adb", "-s", ADB_SERIAL, *args],
        capture_output=True,
        text=True,
        timeout=20,
    )
    return out.stdout


def _dump() -> str:
    _adb("shell", f"uiautomator dump {DUMP}")
    return _adb("shell", f"cat {DUMP}")


def _tap_text(xml: str, text: str, attr: str = "text") -> bool:
    pat = re.compile(
        rf'<node[^>]*{attr}="{re.escape(text)}"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"'
    )
    m = pat.search(xml)
    if not m:
        return False
    x1, y1, x2, y2 = map(int, m.groups())
    _adb("shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))
    return True


def cmd_bridge_status(_):
    print(json.dumps(_get(BRIDGE, "/session/status"), indent=1))
    print(json.dumps(_eval(400), indent=1))


def cmd_fb_status(_):
    d = _get(FBS, "/debug/page-text")
    print(json.dumps(d, indent=1)[:2000])


def cmd_approve_scan(_):
    print("== bridge :9223")
    print(json.dumps(_eval(700), indent=1))
    print("== facebook sidecar :9226")
    d = _get(FBS, "/debug/page-text")
    t = d.get("text", "") if isinstance(d, dict) else str(d)
    print(d.get("url", "") if isinstance(d, dict) else "")
    print(t[:700])
    hits = [s for s in ("Was this you", "Check your notifications", "approve", "approve the login") if s.lower() in t.lower()]
    print("\napproval markers:", hits or "none")


def cmd_bridge_login(args):
    pw = _env("INSTAGRAM_PASSWORD")
    user = args.username

    st = _get(BRIDGE, "/session/status")
    if st.get("status") != "waiting" or st.get("platform") != "instagram":
        r = _post(BRIDGE, "/session/start", {"platform": "instagram", "interactive": True})
        print("session/start:", json.dumps(r)[:200])
        time.sleep(6)

    page = _eval()
    print("page:", page.get("url"), "| inputs:", page.get("inputs"))

    if "email" not in (page.get("inputs") or []):
        rect = _rect_of("Use another profile")
        if not rect:
            rect = _rect_of("Log in")
        if not rect:
            raise SystemExit("no 'Use another profile' control visible — dump page and retry")
        r = _post(BRIDGE, "/session/mouse-click", {"x": rect["x"], "y": rect["y"]})
        print("mouse-click picker:", json.dumps(r)[:150])
        time.sleep(4)
        page = _eval()
        print("after:", page.get("inputs"))

    if "email" not in (page.get("inputs") or []):
        raise SystemExit("credential form did not render")

    print("fill:", _post(BRIDGE, "/session/fill", {"selector": "input[name=email]", "value": user}))
    print("fill:", _post(BRIDGE, "/session/fill", {"selector": "input[name=pass]", "value": pw}))

    rect = _rect_of("Log in")
    if rect:
        _post(BRIDGE, "/session/mouse-click", {"x": rect["x"], "y": rect["y"]})
    else:
        _post(BRIDGE, "/session/click", {"selector": "button[type=submit]"})
    for _ in range(10):
        time.sleep(3)
        page = _eval(400)
        url = page.get("url", "")
        if "login" not in url:
            break
    print(json.dumps(page, indent=1))


def cmd_profiles(args):
    focus = _adb("shell", "dumpsys window | grep mCurrentFocus")
    if "instagram" not in focus:
        _adb("shell", "monkey -p com.instagram.android -c android.intent.category.LAUNCHER 1")
        time.sleep(5)
    xml = _dump()
    if _tap_text(xml, "Options", "content-desc"):
        time.sleep(3)
        xml = _dump()
    if _tap_text(xml, "Meta Account"):
        time.sleep(4)
        xml = _dump()
    if _tap_text(xml, "Manage account"):
        time.sleep(3)
    seen: set[str] = set()
    for _ in range(4):
        xml = _dump()
        for m in re.finditer(r'content-desc="Manage ([^",]+), Manage"', xml):
            seen.add(m.group(1))
        for m in re.finditer(r'content-desc="((?:Facebook|Instagram|Threads|AI, devices and more))"', xml):
            seen.add("platform:" + m.group(1))
        _adb("shell", "input swipe 540 1700 540 700 400")
        time.sleep(1.5)
    print("\n".join(sorted(seen)) or "no profiles parsed — run probe")


def main():
    global ADB_SERIAL
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--device", default=ADB_SERIAL, help="adb serial (wireless port rotates)")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("profiles", "bridge-status", "fb-sidecar-status", "approve-scan"):
        sp = sub.add_parser(name)
        sp.set_defaults(func=None)
    sp = sub.add_parser("bridge-login")
    sp.add_argument("username")
    args = p.parse_args()
    ADB_SERIAL = args.device
    {
        "profiles": cmd_profiles,
        "bridge-status": cmd_bridge_status,
        "fb-sidecar-status": cmd_fb_status,
        "approve-scan": cmd_approve_scan,
        "bridge-login": cmd_bridge_login,
    }[args.cmd](args)


if __name__ == "__main__":
    main()
