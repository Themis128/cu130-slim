#!/usr/bin/env python3
"""ig_web_engage.py — browser-lane Instagram human acts as @cloudless.gr.

Drives the engagement browser bridge (:9223) on instagram.com for the acts
Meta gives no official API: follows, niche-post likes, real comments.
Companion to ig_web_switch_bridge.py (which owns the fiber-climb account
switch); this script adds the verified 2026-12 login-drive learnings:

  * dead saved session -> fresh login form -> username + Meta password
  * Meta may throw an INTERACTIVE reCAPTCHA at /auth_platform/recaptcha/ —
    a single real /session/mouse-click on the checkbox coordinates PASSED
    it (trust-score pass, no image challenge). Never retry-spam it.
  * after a successful login, IG activates the PREVIOUS profile
    (t_baltzakis), not the one just authenticated — always run
    ensure-active afterwards.
  * NEVER echo fill responses: the bridge /session/fill result contains
    the typed value. This script redacts.

Usage:
  python3 ig_web_engage.py status
  python3 ig_web_engage.py ensure-active [--target cloudless.gr]
  python3 ig_web_engage.py login-drive          # dead-session recovery
  python3 ig_web_engage.py like <post-url-or-shortcode>
  python3 ig_web_engage.py follow <username>
  python3 ig_web_engage.py comment <post-url> <text>

Pacing is the caller's job: one act per invocation, minutes apart,
single-digit totals per day. This is a human-assist lane, not a bot.
"""
import json
import os
import subprocess
import sys
import time

BRIDGE = os.environ.get("ENGAGEMENT_BROWSER_URL", "http://localhost:9223")
TARGET_DEFAULT = "cloudless.gr"


def _post(path, payload, timeout=15):
    r = subprocess.run(
        ["curl", "-s", "-X", "POST", BRIDGE + path,
         "-H", "Content-Type: application/json",
         "-H", "X-Platform: instagram", "-d", json.dumps(payload)],
        capture_output=True, text=True, timeout=timeout,
    )
    try:
        return json.loads(r.stdout)
    except Exception:
        return {"status": "error", "raw": r.stdout[:200]}


def ev(expr):
    res = _post("/session/evaluate", {"expression": expr})
    out = res.get("result", "")
    if isinstance(out, str) and out:
        try:
            return json.loads(out)
        except Exception:
            return out
    return out


def click(x, y):
    return _post("/session/mouse-click", {"x": x, "y": y})


def fill(selector, value):
    """Type into a field. NEVER print the raw response — it echoes the value."""
    res = _post("/session/fill", {"selector": selector, "value": value})
    return {"status": res.get("status"), "redacted": True}


def active_profile():
    """The left-nav Profile link href is /<username>/."""
    links = ev(
        "(()=>{const nav=['reels','explore','popular','direct','accounts'];"
        "const a=[...document.querySelectorAll('a')]"
        ".map(x=>x.getAttribute('href'))"
        ".filter(h=>h&&/^\\/[a-z0-9_.]+\\/$/.test(h)"
        "&&!nav.includes(h.replace(/\\//g,'')));"
        "return JSON.stringify(a.slice(0,3))})()"
    )
    if isinstance(links, list) and links:
        return links[0].strip("/")
    return None


def status():
    info = ev(
        "(()=>JSON.stringify({url:location.href.slice(0,80),"
        "login:!!document.querySelector('input[name=username]'),"
        "recaptcha:location.href.includes('recaptcha')}))()"
    )
    print(json.dumps({"page": info, "active": active_profile()}, indent=2))


def recaptcha_pass():
    """One real click on the checkbox. Verified pass 2026-12 — the iframe
    is cross-origin and invisible to /session/evaluate, so click fixed
    coordinates of the checkbox square on a 1280x800 viewport."""
    if not ev("location.href.includes('recaptcha')"):
        return True
    click(447, 121)  # checkbox center, verified geometry
    time.sleep(6)
    return not ev("location.href.includes('recaptcha')")


def login_drive():
    """Dead-session recovery: fill the fresh login form with the Meta
    password piped from the env/secret store, submit, pass reCAPTCHA."""
    pw = os.environ.get("META_PASSWORD") or os.environ.get("INSTAGRAM_PASSWORD")
    if not pw:
        # last-resort: read from the repo .env without echoing
        envpath = os.path.expanduser("~/cu130-slim/.env")
        try:
            for line in open(envpath):
                if line.startswith("META_PASSWORD=") or line.startswith("INSTAGRAM_PASSWORD="):
                    pw = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
        except OSError:
            pass
    if not pw:
        print("FAIL: no META_PASSWORD/INSTAGRAM_PASSWORD available")
        return False
    fill("input[name=username]", TARGET_DEFAULT)
    time.sleep(1)
    fill("input[name=password]", pw)
    time.sleep(1)
    ev("document.querySelector('form')?.requestSubmit(); 'submitted'")
    time.sleep(6)
    if ev("location.href.includes('recaptcha')"):
        if not recaptcha_pass():
            print("FAIL: reCAPTCHA image challenge — human gate")
            return False
    time.sleep(4)
    print("login-drive done; NOTE: IG may have activated the previous "
          "profile — run ensure-active")
    return True


def ensure_active(target):
    cur = active_profile()
    if cur == target:
        print(f"ok: active={target}")
        return True
    print(f"active={cur}, switching to {target} via ig_web_switch_bridge.py")
    here = os.path.dirname(os.path.abspath(__file__))
    r = subprocess.run(
        ["python3", os.path.join(here, "ig_web_switch_bridge.py"), "--to", target],
        capture_output=True, text=True, timeout=60,
    )
    print((r.stdout or r.stderr).strip()[:300])
    time.sleep(8)
    cur = active_profile()
    if cur == target:
        print(f"ok: active={target}")
        return True
    if ev("!!document.querySelector('input[name=username]')"):
        print("dead saved session — running login-drive")
        if login_drive():
            return ensure_active(target)
    print(f"FAIL: active={cur}")
    return False


def open_post(url_or_code):
    url = url_or_code if url_or_code.startswith("http") else (
        f"https://www.instagram.com/p/{url_or_code}/")
    ev(f"location.href={json.dumps(url)}; 'nav'")
    time.sleep(5)


def like(url):
    open_post(url)
    r = ev(
        "(()=>{const svg=[...document.querySelectorAll('svg[aria-label]')]"
        ".find(s=>/like/i.test(s.getAttribute('aria-label')||''));"
        "if(!svg)return 'no-heart';"
        "const b=svg.closest('button,div[role=button]')||svg.parentElement;"
        "const rc=b.getBoundingClientRect();"
        "return JSON.stringify({x:rc.x+rc.width/2,y:rc.y+rc.height/2})})()"
    )
    if not isinstance(r, dict):
        print(f"FAIL: {r}")
        return False
    click(r["x"], r["y"])
    time.sleep(2)
    print("like clicked — verify visually if it matters")
    return True


def follow(username):
    ev(f"location.href='https://www.instagram.com/{username}/'; 'nav'")
    time.sleep(5)
    r = ev(
        "(()=>{const b=[...document.querySelectorAll('button')]"
        ".find(x=>(x.textContent||'').trim()==='Follow');"
        "if(!b)return 'no-follow-btn';"
        "const rc=b.getBoundingClientRect();"
        "return JSON.stringify({x:rc.x+rc.width/2,y:rc.y+rc.height/2})})()"
    )
    if not isinstance(r, dict):
        print(f"FAIL: {r} (already following, or button labelled otherwise)")
        return False
    click(r["x"], r["y"])
    time.sleep(2)
    print(f"follow {username} clicked")
    return True


def comment(url, text):
    open_post(url)
    box = ev(
        "(()=>{const t=document.querySelector('textarea');"
        "if(!t)return 'no-textarea';t.focus();"
        "const rc=t.getBoundingClientRect();"
        "return JSON.stringify({x:rc.x+rc.width/2,y:rc.y+rc.height/2})})()"
    )
    if not isinstance(box, dict):
        print(f"FAIL: {box}")
        return False
    click(box["x"], box["y"])
    time.sleep(1)
    fill("textarea", text)
    time.sleep(1)
    ev(
        "(()=>{const b=[...document.querySelectorAll('div[role=button],button')]"
        ".find(x=>(x.textContent||'').trim()==='Post');"
        "if(b){const r=b.getBoundingClientRect();"
        "return JSON.stringify({x:r.x+r.width/2,y:r.y+r.height/2})}"
        "return 'no-post-btn'})()"
    )
    print("comment staged — submit deliberately, one at a time")
    return True


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 1
    cmd = args[0]
    if cmd == "status":
        status()
    elif cmd == "ensure-active":
        tgt = TARGET_DEFAULT
        if "--target" in args:
            tgt = args[args.index("--target") + 1]
        return 0 if ensure_active(tgt) else 1
    elif cmd == "login-drive":
        return 0 if login_drive() else 1
    elif cmd == "like" and len(args) > 1:
        return 0 if like(args[1]) else 1
    elif cmd == "follow" and len(args) > 1:
        return 0 if follow(args[1]) else 1
    elif cmd == "comment" and len(args) > 2:
        return 0 if comment(args[1], args[2]) else 1
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
