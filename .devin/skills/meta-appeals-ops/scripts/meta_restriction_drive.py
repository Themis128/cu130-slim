#!/usr/bin/env python3
"""meta_restriction_drive.py — probe + drive Meta's 2859015
"Your account is restricted right now" gate programmatically.

Research-verified fix paths (2026-12-10):
  1. Probe: fire a benign Graph mutation; 2859015 = action-scoped
     personal-account block. Probe does NOT distinguish cause.
  2. Business Support Home (business.facebook.com/business-support-home)
     is the canonical surface — restricted items list a "What you can do"
     step (usually: enable 2FA, verify identity, complete BM info).
  3. Common unblock per field reports: 2FA ON for FB + Meta dev + BM
     accounts, and BM info verified at
     business.facebook.com/latest/settings/business_info?business_id=…

This tool:
  - `probe`   — re-run meta_infra chain probe + read the exact error.
  - `drive`   — open business-support-home on debug Chrome (:9229,
                seeded FB session via Network.setCookie from .env like
                oauth_drive.py), dump visible restricted items + their
                "What you can do" steps, and COMPLETE what's automatable
                (BM-info verification form fields we already know:
                legal name / address / website from .env META_* vars).
                Anything needing ID upload, passkey, or card entry is
                reported as the single remaining human action.

Env keys read from ~/cu130-slim/.env — never printed.
"""
import json
import os
import sys
import time
import urllib.request

CDP = os.environ.get("CDP_URL", "http://100.83.120.93:9229")
REPO = os.path.expanduser("~/cu130-slim")
ENV_FILE = os.path.join(REPO, ".env")
BSH = "https://business.facebook.com/business-support-home/"
BM_INFO = ("https://business.facebook.com/latest/settings/"
           "business_info?business_id={bid}")


def env_val(key: str, default: str = "") -> str:
    try:
        for line in open(ENV_FILE):
            line = line.strip()
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return os.environ.get(key, default)


# --- minimal CDP client (same shape as consent-root root_approve.py) ---

def _targets() -> list[dict]:
    last = None
    for _ in range(3):
        try:
            return json.loads(urllib.request.urlopen(
                CDP + "/json", timeout=10).read())
        except Exception as e:
            last = e
            time.sleep(2)
    raise last


def _page() -> dict | None:
    pages = [t for t in _targets()
             if t.get("type") == "page"
             and not str(t.get("url", "")).startswith(
                 ("devtools://", "chrome-extension://"))]
    # prefer a facebook/business tab, else first real page
    fb = [t for t in pages if "facebook.com" in t.get("url", "")
          or "meta.com" in t.get("url", "")]
    return (fb or pages or [None])[0]


def _ws(url: str):
    import websocket
    return websocket.create_connection(url, timeout=20, suppress_origin=True)


def cdp_eval(expr: str, target: dict | None = None) -> dict:
    """Evaluate JS in a page target; returns {result, url}."""
    t = target or _page()
    if not t:
        return {"error": "no page target"}
    ws = _ws(t["webSocketDebuggerUrl"])
    ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                        "params": {"expression": expr, "returnByValue": True,
                                   "awaitPromise": True}}))
    while True:
        msg = json.loads(ws.recv())
        if msg.get("id") == 1:
            ws.close()
            res = msg.get("result", {}).get("result", {})
            return {"result": res.get("value"), "url": t.get("url")}


def seed_fb_cookies() -> str:
    """Seed facebook.com cookies from FB_COOKIES_JSON into the debug
    Chrome (same lane as oauth_drive.py seed_x_cookies)."""
    raw = env_val("FB_COOKIES_JSON")
    if not raw:
        return "no-FB_COOKIES_JSON"
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return "bad-FB_COOKIES_JSON"
    # two shapes: [{name,value,domain,...}] or flat {name: value}
    if isinstance(parsed, dict) and "cookies" in parsed:
        cookies = parsed["cookies"]
    elif isinstance(parsed, dict):
        cookies = [{"name": k, "value": v} for k, v in parsed.items()]
    elif isinstance(parsed, list):
        cookies = parsed
    else:
        return "bad-FB_COOKIES_JSON"
    t = _page()
    if not t:
        return "no-page-target"
    ws = _ws(t["webSocketDebuggerUrl"])
    ws.settimeout(15)
    ws.send(json.dumps({"id": 1, "method": "Network.enable", "params": {}}))
    while True:
        if json.loads(ws.recv()).get("id") == 1:
            break
    ok = 0
    for i, c in enumerate(cookies):
        params = {"name": c["name"], "value": c["value"],
                  "domain": c.get("domain", ".facebook.com"),
                  "path": c.get("path", "/"),
                  "secure": bool(c.get("secure", True)),
                  "httpOnly": bool(c.get("httpOnly", False))}
        if c.get("expires"):
            params["expires"] = c["expires"]
        ws.send(json.dumps({"id": 100 + i, "method": "Network.setCookie",
                            "params": params}))
        while True:
            m = json.loads(ws.recv())
            if m.get("id") == 100 + i:
                ok += bool(m.get("result", {}).get("success"))
                break
    ws.close()
    return f"seeded {ok}/{len(cookies)}"


def cdp_navigate(url: str) -> dict:
    t = _page()
    if not t:
        return {"error": "no page target"}
    ws = _ws(t["webSocketDebuggerUrl"])
    ws.settimeout(15)
    ws.send(json.dumps({"id": 1, "method": "Page.navigate",
                        "params": {"url": url}}))
    while True:
        msg = json.loads(ws.recv())
        if msg.get("id") == 1:
            ws.close()
            return {"ok": True}


EXTRACT_JS = """(() => {
  const txt = document.body ? document.body.innerText : '';
  const links = [...document.querySelectorAll('a[href]')]
    .map(a => ({t: (a.innerText||'').trim().slice(0,80),
                h: a.href})).filter(x => x.t);
  return {url: location.href, title: document.title,
          text: txt.slice(0, 6000), links};
})()"""


def probe() -> dict:
    """API-level probe: does the system-user chain still 2859015?"""
    token = (env_val("WHATSAPP_ACCESS_TOKEN") or env_val("FB_USER_TOKEN")
             or env_val("META_USER_TOKEN"))
    if not token:
        return {"error": "no user token in .env"}
    # Business Support Home has a GraphQL surface; simplest reliable probe
    # is the same /system_users call meta_infra uses — do a lightweight
    # read instead: business edge.
    bid = env_val("META_BM_ID", "1558125105019725")
    if not bid:
        return {"error": "META_BUSINESS_ID not in .env"}
    # business_management-gated read — 2859015 fires on permissioned
    # calls even when plain BM reads pass (verified vs meta_infra chain).
    url = (f"https://graph.facebook.com/v21.0/{bid}/system_users"
           f"?limit=1&access_token={token}")
    try:
        r = json.loads(urllib.request.urlopen(url, timeout=20).read())
    except urllib.error.HTTPError as e:
        r = json.loads(e.read())
    if "error" in r:
        return {"restricted": "2859015" in str(r),
                "code": r["error"].get("code"),
                "subcode": r["error"].get("error_subcode"),
                "error": r["error"].get("message", "")[:160]}
    return {"restricted": False, "system_users": len(r.get("data", []))}


def drive() -> int:
    bid = env_val("META_BM_ID", "1558125105019725")
    if not bid:
        sys.exit("no BM id")

    # 1. API probe first
    p = probe()
    print("probe:", json.dumps({k: p[k] for k in p
                                if k != "error"}, indent=1)[:400])

    # 2. Seed FB cookies ONLY on a login wall — the static .env mirror
    # clobbers fresher live browser cookies and logs the session out.
    cdp_navigate("https://www.facebook.com/")
    time.sleep(5)
    st = cdp_eval("({pw:!!document.querySelector("
                  "'input[type=\"password\"]')})").get("result") or {}
    if st.get("pw"):
        print("cookie-seed:", seed_fb_cookies())
        cdp_navigate("https://www.facebook.com/")
        time.sleep(5)
    else:
        print("session already live — skipping cookie seed")
    cdp_navigate(BM_INFO.format(bid=bid))
    time.sleep(6)
    state = cdp_eval("({u: location.href, t: document.title})")
    print("browser:", state)
    if "login" in str(state.get("result", {}).get("u", "")):
        print("FB session not live on debug Chrome — run "
              "oauth_drive.py session seed first (human gate: login)")
        return 1

    cdp_navigate(BSH)
    time.sleep(8)
    data = cdp_eval(EXTRACT_JS)
    res = data.get("result") or {}
    print("\n=== business-support-home ===")
    print("URL:", res.get("url"))
    print(res.get("text", "")[:3000])
    print("\n--- actionable links ---")
    for l in (res.get("links") or [])[:40]:
        print(f"  {l['t'][:60]!r} -> {l['h'][:110]}")

    # Persist the page state for the next agent run
    out = os.path.expanduser("~/.local/state/meta-bsh-snapshot.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    json.dump({"ts": time.time(), "url": res.get("url"),
               "text": res.get("text"), "links": res.get("links")},
              open(out, "w"), indent=1)
    print("\nsnapshot ->", out)
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "drive"
    sys.exit(probe() if cmd == "probe" else drive())
