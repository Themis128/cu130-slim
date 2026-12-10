#!/usr/bin/env python3
"""oauth_drive.py — complete an OAuth authorize flow on the Windows debug
Chrome via the CDP relay (100.83.120.93:9229 — :9222 is a Lenovo WebView2
on this host, :9229 is the chrome-debug-profile relay).

    oauth_drive.py x <authorize_url>      # seed X cookies, drive approve
    oauth_drive.py linkedin <authorize_url>
    oauth_drive.py <platform> <url> [--no-seed]

The callback lands server-side (social.cloudless.gr/api/v1/auth/oauth/*)
— this script only needs the browser to reach the redirect. It polls the
tab's location until the URL leaves the provider domain or hits the
callback, then reports. Never prints tokens/codes.
"""
import json
import os
import sys
import time
import urllib.request

CDP = os.environ.get("CDP_URL", "http://100.83.120.93:9229")
ENV = os.path.expanduser("~/cu130-slim/.env")

PROVIDERS = {
    "x": {
        "done_hosts": ("social.cloudless.gr", "localhost", "127.0.0.1"),
        "leave_hosts": ("x.com", "twitter.com"),
        "approve_re": r"authoriz|approve|allow|continue",
    },
    "twitter": "x",
    "linkedin": {
        "done_hosts": ("social.cloudless.gr", "localhost", "127.0.0.1"),
        "leave_hosts": ("linkedin.com", "licdn.com"),
        "approve_re": r"allow|authorize|continue",
    },
}


def env(key):
    for line in open(ENV):
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _ws(url):
    import websocket
    # /json reports ws://localhost:9229 — WSL must dial the relay IP instead
    host_ip = CDP.split("://", 1)[1].split(":", 1)[0]
    url = url.replace("localhost", host_ip).replace("127.0.0.1", host_ip)
    last = None
    for _ in range(6):
        try:
            return websocket.create_connection(
                url, timeout=20, suppress_origin=True)
        except Exception as e:
            last = e
            time.sleep(3)
    raise last


def _send(ws, method, params=None, _id=[0]):
    _id[0] += 1
    ws.send(json.dumps({"id": _id[0], "method": method, "params": params or {}}))
    while True:
        msg = json.loads(ws.recv())
        if msg.get("id") == _id[0]:
            return msg


def _eval(ws, expr):
    r = _send(ws, "Runtime.evaluate",
              {"expression": expr, "returnByValue": True, "awaitPromise": True})
    res = r.get("result", {}).get("result", {})
    return res.get("value")


def new_tab(url="about:blank"):
    import urllib.parse
    last = None
    for _ in range(6):
        try:
            req = urllib.request.Request(
                f"{CDP}/json/new?{urllib.parse.quote(url, safe='')}", method="PUT")
            with urllib.request.urlopen(req, timeout=10) as f:
                return json.loads(f.read())
        except Exception as e:
            last = e
            time.sleep(3)
    raise last


def seed_x_cookies(ws):
    """Inject X auth_token + ct0 from .env via Network.setCookie."""
    token = env("X_WEB_AUTH_TOKEN")
    ct0 = env("X_WEB_CT0")
    cookies_json = env("X_WEB_COOKIES_JSON")
    if cookies_json:
        try:
            for c in json.loads(cookies_json):
                if c.get("name") in ("auth_token", "ct0") and c.get("value"):
                    _send(ws, "Network.setCookie", {
                        "name": c["name"], "value": c["value"],
                        "domain": c.get("domain", ".x.com"),
                        "path": "/", "secure": True, "httpOnly": c["name"] == "auth_token",
                    })
            return "cookies-json"
        except Exception:
            pass
    if token:
        for dom in (".x.com", ".twitter.com"):
            _send(ws, "Network.setCookie", {
                "name": "auth_token", "value": token,
                "domain": dom, "path": "/", "secure": True, "httpOnly": True})
        if ct0:
            for dom in (".x.com", ".twitter.com"):
                _send(ws, "Network.setCookie", {
                    "name": "ct0", "value": ct0,
                    "domain": dom, "path": "/", "secure": True})
        return "env-cookies"
    return "no-cookies"


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    platform = PROVIDERS.get(sys.argv[1], sys.argv[1])
    if isinstance(platform, str):
        platform = PROVIDERS[platform]
    url = sys.argv[2]
    no_seed = "--no-seed" in sys.argv

    tab = new_tab("about:blank")
    ws = _ws(tab["webSocketDebuggerUrl"])
    _send(ws, "Page.enable")
    _send(ws, "Runtime.enable")
    _send(ws, "Network.enable")

    seeded = ""
    if platform is PROVIDERS["x"] and not no_seed:
        seeded = seed_x_cookies(ws)
        print(f"seed: {seeded}")

    _send(ws, "Page.navigate", {"url": url})

    deadline = time.time() + 180
    approved = False
    last_url = ""
    while time.time() < deadline:
        time.sleep(4)
        loc = _eval(ws, "location.href") or ""
        title = _eval(ws, "document.title") or ""
        if loc != last_url:
            print(f"  url: {loc[:110]}")
            last_url = loc
        host = loc.split("/")[2] if "://" in loc else ""
        if any(h in host for h in platform["done_hosts"]) and ("code=" in loc or "callback" in loc or "oauth" in loc):
            print("CALLBACK reached — flow complete")
            break
        if any(h in host for h in platform["leave_hosts"]) is False and host:
            # off-provider and not obviously the callback — could be done page
            if "code=" in loc or "state=" in loc:
                print("CALLBACK reached — flow complete")
                break
        if not approved:
            js = f"""
              (() => {{
                const els = [...document.querySelectorAll(
                  'button, input[type=submit], a[role=button], [role=button]')];
                const b = els.find(e =>
                  /{platform['approve_re']}/i.test(
                    (e.innerText||'') + ' ' + (e.value||'') + ' ' +
                    (e.getAttribute('aria-label')||'')));
                if (b && b.offsetParent !== null) {{ b.click(); return 'clicked'; }}
                return 'none';
              }})()
            """
            r = _eval(ws, js)
            if r == "clicked":
                print("  clicked approve/continue")
                approved = True
        # login wall detection for x
        if platform is PROVIDERS["x"] and "login" in loc and "x.com" in loc:
            print("  X login wall — session cookies may be dead")
    else:
        print("TIMEOUT waiting for callback")
    try:
        ws.close()
    except Exception:
        pass
    # close the tab
    try:
        tid = tab.get("id")
        urllib.request.urlopen(f"{CDP}/json/close/{tid}", timeout=5).read()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
