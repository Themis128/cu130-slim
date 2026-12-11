"""cdp_ctx.py — shared CDP helpers for the debug Chrome lanes.

Lanes:
  desktop debug chrome :9229  — Windows host, reachable from WSL as
                                http://192.168.96.1:9229 (also try
                                http://localhost:9229 / 100.83.120.93:9229).
                                Carries the Themistoklis FB session — NEVER
                                drive logged-in surfaces from fresh contexts;
                                use create_incognito() for logged-out flows.
  phone chrome :19333        — Galaxy S22+ via `adb forward tcp:19333
                                localabstract:chrome_devtools_remote`.
                                Real-device fingerprint — passes reCAPTCHA
                                Enterprise invisibly where desktop always
                                gets image challenges.

Every helper returns plain dicts/strings; secrets are never printed.
"""
from __future__ import annotations

import json
import time
import urllib.request

import websocket  # websocket-client

DESKTOP = "http://192.168.96.1:9229"
PHONE = "http://localhost:19333"


def _get(base: str, path: str, timeout: int = 20):
    return json.loads(urllib.request.urlopen(base + path, timeout=timeout).read())


def browser_ws(base: str):
    ver = _get(base, "/json/version")
    return websocket.create_connection(
        ver["webSocketDebuggerUrl"], timeout=60, suppress_origin=True
    )


class Page:
    """Attached page target with send()/ev() helpers."""

    def __init__(self, wsurl: str, timeout: int = 60):
        self.ws = websocket.create_connection(wsurl, timeout=timeout,
                                              suppress_origin=True)
        self._id = 0

    def send(self, method: str, params: dict | None = None):
        self._id += 1
        self.ws.send(json.dumps({"id": self._id, "method": method,
                                 "params": params or {}}))
        while True:
            r = json.loads(self.ws.recv())
            if r.get("id") == self._id:
                return r

    def ev(self, expression: str):
        r = self.send("Runtime.evaluate",
                      {"expression": expression, "returnByValue": True,
                       "awaitPromise": True})
        res = r.get("result", {})
        if "exceptionDetails" in res:
            return "EXC " + json.dumps(res["exceptionDetails"])[:300]
        return res.get("result", {}).get("value")

    def navigate(self, url: str, wait: float = 7):
        self.send("Page.navigate", {"url": url})
        time.sleep(wait)
        return self.ev("location.href") or ""

    def body_text(self, limit: int = 4000):
        return (self.ev(f"document.body.innerText.slice(0,{limit})") or "")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def create_incognito(base: str, url: str = "about:blank",
                     settle: float = 8) -> tuple[str, str, Page]:
    """Fresh cookie-less browser context + target. Returns (ctx_id, target_id, Page).

    The context persists until dispose_browser_context() — keep the id if you
    need to return to the same session (e.g. recovery code entry later).
    """
    bws = browser_ws(base)
    bid = [0]

    def bsend(m, p=None):
        bid[0] += 1
        bws.send(json.dumps({"id": bid[0], "method": m, "params": p or {}}))
        while True:
            r = json.loads(bws.recv())
            if r.get("id") == bid[0]:
                return r

    ctx = bsend("Target.createBrowserContext", {})["result"]["browserContextId"]
    tid = bsend("Target.createTarget",
                {"url": url, "browserContextId": ctx})["result"]["targetId"]
    wsurl = None
    for _ in range(40):
        time.sleep(0.5)
        for t in _get(base, "/json"):
            if t.get("id") == tid and t.get("webSocketDebuggerUrl"):
                wsurl = t["webSocketDebuggerUrl"]
                break
        if wsurl:
            break
    if not wsurl:
        raise RuntimeError(f"target {tid} never appeared in /json")
    time.sleep(settle)
    return ctx, tid, Page(wsurl)


def attach_existing(base: str, target_id: str) -> Page:
    tabs = _get(base, "/json")
    hit = [t for t in tabs if t.get("id") == target_id]
    if not hit or not hit[0].get("webSocketDebuggerUrl"):
        raise RuntimeError(f"target {target_id} not found")
    return Page(hit[0]["webSocketDebuggerUrl"])


def dispose_context(base: str, ctx_id: str):
    bws = browser_ws(base)
    bws.send(json.dumps({"id": 1, "method": "Target.disposeBrowserContext",
                         "params": {"browserContextId": ctx_id}}))
    try:
        bws.recv()
    except Exception:
        pass
    bws.close()


def list_pages(base: str):
    return [{"id": t["id"], "type": t.get("type"), "url": t.get("url", "")}
            for t in _get(base, "/json") if t.get("type") == "page"]
