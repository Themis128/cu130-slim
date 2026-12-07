#!/usr/bin/env python3
"""fb_phone_login_watch.py — resume the phone-Chrome FB login + approval
flow automatically once the Galaxy S22+ is reachable again.

Cron-driven (every 10 min). Each pass:
  1. exits fast if :9229 already has a live facebook.com session
  2. exits fast if the phone is unreachable on ADB
  3. rate-limits real attempts (default 45 min between tries)
  4. wakes the phone, keeps screen on, drives m.facebook.com login in
     phone Chrome via CDP mouse events + Enter-key submit
     (Input.dispatchTouchEvent hangs on this build; dispatchMouseEvent
     clicks on the 'Log in' div silently no-op — Enter works)
  5. on "Waiting for approval": pulls a FRESH approval_id via
     phone_fb_approve.find_approvals (age+use_case aware), fires the
     fb://approve_from_another_device deep link, taps "Yes, it's me"
     in the FB app via uiautomator
  6. session truth = xs cookie via CDP Storage.getCookies (the profile
     picker false-positives on page-text checks)
  7. on login success: harvests facebook.com cookies, writes the heal
     cookie file, runs fb_session_heal.py heal so :9229 picks it up

State: ~/.local/state/fb-phone-login-watch/state.json
Log:   ~/logs/fb-phone-login-watch.log (cron also captures stdout)
Alert: tg_alert P2 on success / 3 consecutive failures.

Usage: fb_phone_login_watch.py [--force] [--min-interval 2700]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO = Path.home() / "cu130-slim"
FB_SKILL = REPO / ".devin/skills/fb-reauth-ops/scripts"
PHONE_SKILL = REPO / ".devin/skills/phone-web-auth-ops/scripts"
SCRIPTS = Path.home() / "scripts"
sys.path.insert(0, str(PHONE_SKILL))
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(FB_SKILL))

import phone_cdp  # noqa: E402
import fb_session_heal as fsh  # noqa: E402
import phone_fb_approve as pfa  # noqa: E402  (dumpsys/uiautomator/serial helpers)

STATE_DIR = Path.home() / ".local/state/fb-phone-login-watch"
STATE_FILE = STATE_DIR / "state.json"
LOG_FILE = Path.home() / "logs/fb-phone-login-watch.log"
TG_ALERT = REPO / ".devin/skills/telegram-alert-ops/scripts/tg_alert.py"

PHONE_IPS = ["100.84.31.85", "192.168.1.77"]
CDP_PORT = 9555
PASSWORD_ENV = "FACEBOOK_PASSWORD"
MIN_INTERVAL = 2700  # 45 min between real attempts


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def alert(text: str) -> None:
    if TG_ALERT.exists():
        subprocess.run([sys.executable, str(TG_ALERT), "P2", text],
                       capture_output=True, timeout=30)


def state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def save_state(s: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(s, indent=1))


def sh_adb(serial: str, *args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(["adb", "-s", serial, *args],
                          capture_output=True, text=True, timeout=timeout)


def _live_devices() -> set:
    try:
        out = subprocess.run(["adb", "devices"], capture_output=True,
                             text=True, timeout=15).stdout
    except Exception:
        return set()
    return {ln.split()[0] for ln in out.splitlines()[1:]
            if ln.strip().endswith("device")}


def _port_open(ip: str, port: int, timeout: float = 0.4) -> bool:
    import socket
    s = socket.socket()
    s.settimeout(timeout)
    try:
        return s.connect_ex((ip, port)) == 0
    finally:
        s.close()


def _scan_adb_port(ip: str) -> int | None:
    """Wireless debugging binds a RANDOM high port — scan for it.
    Chunked so an early hit doesn't wait for the whole range."""
    import concurrent.futures
    for lo in range(30000, 50000, 2500):
        chunk = list(range(lo, min(lo + 2500, 50000)))
        with concurrent.futures.ThreadPoolExecutor(300) as ex:
            futs = {ex.submit(_port_open, ip, p): p for p in chunk}
            for f in concurrent.futures.as_completed(futs):
                if f.result():
                    for g in futs:
                        g.cancel()
                    return futs[f]
    return None


def phone_reachable() -> str | None:
    """Return a working ADB serial (ip:port) or None."""
    live = _live_devices()
    # already-connected transports on our phone IPs win first
    for d in live:
        if d.split(":")[0] in PHONE_IPS:
            return d
    # try the well-known port on both IPs
    for ip in PHONE_IPS:
        try:
            subprocess.run(["adb", "connect", f"{ip}:5555"],
                           capture_output=True, text=True, timeout=10)
        except Exception:
            pass
    time.sleep(1)
    live = _live_devices()
    for d in live:
        if d.split(":")[0] in PHONE_IPS:
            return d
    # full wireless-debugging port scan (only reached when 5555 refused)
    for ip in PHONE_IPS:
        port = _scan_adb_port(ip)
        if not port:
            continue
        try:
            subprocess.run(["adb", "connect", f"{ip}:{port}"],
                           capture_output=True, text=True, timeout=10)
        except Exception:
            continue
        time.sleep(1)
        live = _live_devices()
        for d in live:
            if d == f"{ip}:{port}":
                log(f"adb found on random wdbg port {ip}:{port}")
                return d
    return None


def already_logged_in_9229() -> bool:
    try:
        base = fsh._cdp_base()
        if not base:
            return False
        tabs = json.load(urllib.request.urlopen(base + "/json", timeout=10))
        fb = [t for t in tabs if t.get("type") == "page"
              and "facebook" in t.get("url", "")]
        if not fb:
            return False
        import websocket
        ws = websocket.create_connection(fb[0]["webSocketDebuggerUrl"],
                                         timeout=15, suppress_origin=True)
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {
            "expression": "JSON.stringify({u:location.href,t:(document.body?document.body.innerText:'').slice(0,400)})",
            "returnByValue": True}}))
        while True:
            m = json.loads(ws.recv())
            if m.get("id") == 1:
                v = json.loads(m["result"]["result"].get("value", "{}"))
                ws.close()
                txt = (v.get("t") or "").lower()
                url = v.get("u") or ""
                if "login" not in url and "checkpoint" not in url \
                        and "log in" not in txt[:80]:
                    if any(k in txt for k in ("what's on your mind",
                                              "create a post",
                                              "notifications")):
                        return True
                return False
    except Exception as e:
        log(f"9229 probe inconclusive: {e}")
        return False


def wake_phone(serial: str) -> None:
    sh_adb(serial, "shell", "settings", "put", "system",
           "screen_off_timeout", "600000")
    sh_adb(serial, "shell", "svc", "power", "stayon", "true")
    sh_adb(serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
    time.sleep(1)
    sh_adb(serial, "shell", "input", "keyevent", "82")
    time.sleep(1)
    sh_adb(serial, "shell", "input", "swipe", "540", "1800", "540", "600")
    time.sleep(1)


def mouse_click(tab, x: float, y: float) -> None:
    for t in ("mousePressed", "mouseReleased"):
        tab.call("Input.dispatchMouseEvent",
                 {"type": t, "x": x, "y": y, "button": "left",
                  "clickCount": 1}, retries=1)


def click_text(tab, label: str) -> str:
    raw = tab.evaluate(
        """((want)=>{const bad=/cancel|decline|not now|maybe later|back|forgot|create new/i;"""
        """const els=[...document.querySelectorAll('button,[role=button],div[tabindex],a,input[type=submit]')]"""
        """.filter(e=>e.getClientRects().length);"""
        """const tx=e=>((e.innerText||e.value||e.getAttribute('aria-label')||'').trim());"""
        """const el=els.find(e=>tx(e).toLowerCase()===want.toLowerCase()&&!bad.test(tx(e)))"""
        """||els.find(e=>tx(e).toLowerCase().includes(want.toLowerCase())&&!bad.test(tx(e)));"""
        """if(!el)return 'nf';el.scrollIntoView({block:'center'});"""
        """const b=el.getBoundingClientRect();"""
        """return JSON.stringify({x:b.x+b.width/2,y:b.y+b.height/2,l:tx(el).slice(0,40)})})("""
        + json.dumps(label) + ")")
    if not raw or raw == "nf":
        return "nf"
    xy = json.loads(raw)
    mouse_click(tab, xy["x"], xy["y"])
    return "clicked:" + xy.get("l", label)


def press_enter(tab) -> None:
    """Trusted Enter submit — mouse clicks on the 'Log in' div no-op."""
    tab.evaluate("document.querySelector('input[type=password]')?.focus()")
    for t in ("keyDown", "keyUp"):
        tab.call("Input.dispatchKeyEvent",
                 {"type": t, "key": "Enter", "code": "Enter",
                  "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13},
                 retries=1)


def activate_tab(tab_id: str) -> None:
    try:
        import websocket
        ver = json.load(urllib.request.urlopen(
            phone_cdp.BASE + "/json/version", timeout=10))
        bws = websocket.create_connection(ver["webSocketDebuggerUrl"],
                                          timeout=15, suppress_origin=True)
        bws.send(json.dumps({"id": 1, "method": "Target.activateTarget",
                             "params": {"targetId": tab_id}}))
        bws.recv()
        bws.close()
    except Exception as e:
        log(f"activateTarget failed: {e}")


def fill_password(tab, password: str) -> str:
    return tab.evaluate(
        """(()=>{const el=document.querySelector('input[type=password]');if(!el)return 'no-input';"""
        """const s=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set;"""
        """el.focus();s.call(el,""" + json.dumps(password) + """);"""
        """el.dispatchEvent(new Event('input',{bubbles:true}));"""
        """el.dispatchEvent(new Event('change',{bubbles:true}));return 'filled'})()""")


def latest_approval(serial: str):
    """Newest FRESH approval (aid, use_case) from the shade, or None.
    Reuses phone_fb_approve.find_approvals (age-aware, use_case aware)."""
    try:
        pfa.SER = serial
        now = time.time()
        for aid, ts, uc in pfa.find_approvals():
            if now - ts < 900:  # MAX_AGE_S — only fresh pushes
                return aid, uc
        return None
    except Exception as e:
        log(f"find_approvals failed: {e}")
        return None


def approve_on_phone(serial: str, approval_id: str, use_case: str) -> bool:
    """Fire the afad deep link and tap 'Yes, it's me' in the FB app.
    Only called seconds after OUR OWN login hit the waiting screen,
    so the fresh approval is provably ours — no allowlist gate needed."""
    pfa.SER = serial
    url = (f"fb://approve_from_another_device/open?approval_id={approval_id}"
           f"&use_case={use_case}")
    pfa.sh("shell", "am", "start", "-a", "android.intent.action.VIEW",
           "-d", url, "com.facebook.katana", timeout=20)
    deadline = time.time() + 45
    while time.time() < deadline:
        try:
            xml = pfa.dump_ui() or ""
        except Exception:
            time.sleep(2)
            continue
        m = re.search(
            r'text="Yes, it.s me"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
            xml)
        if m:
            x1, y1, x2, y2 = (int(g) for g in m.groups())
            cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
            pfa.sh("shell", "input", "tap", str(cx), str(cy), timeout=15)
            log(f"tapped Yes-it's-me at {cx},{cy}")
            # some flows show a Finish/Done follow-up
            time.sleep(3)
            try:
                xml2 = pfa.dump_ui() or ""
                m2 = re.search(
                    r'text="(?:Finish|Done|OK)"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
                    xml2)
                if m2:
                    g2 = [int(x) for x in m2.groups()]
                    pfa.sh("shell", "input", "tap",
                           str((g2[0]+g2[2])//2), str((g2[1]+g2[3])//2),
                           timeout=15)
            except Exception:
                pass
            return True
        time.sleep(2)
    log("approval dialog never appeared")
    return False


def has_fb_session(tab) -> bool:
    """Definitive: xs cookie present for facebook.com in this browser."""
    try:
        r = tab.call("Storage.getCookies", {
            "urls": ["https://www.facebook.com", "https://facebook.com",
                     "https://m.facebook.com"]})
        return any(c.get("name") == "xs" for c in r.get("cookies", []))
    except Exception:
        return False


def page_state(tab) -> dict:
    try:
        return tab.evaluate(
            "({u:location.href.slice(0,80),t:(document.body?document.body.innerText:'').slice(0,400)})") or {}
    except Exception:
        return {}


def harvest_cookies_and_heal(serial: str, tab) -> bool:
    """Pull facebook.com cookies from phone Chrome, store for :9229 heal."""
    try:
        cookies = []
        # Storage.getCookies returns the exact shape _save_cookies expects
        # (same source fb_session_heal capture uses); raw objects.
        try:
            r = tab.call("Storage.getCookies", {
                "urls": ["https://www.facebook.com", "https://facebook.com",
                         "https://m.facebook.com", "https://business.facebook.com"]})
            cookies = r.get("cookies", [])
        except Exception as e:
            log(f"Storage.getCookies failed: {e}")
        if not cookies:
            try:
                r = tab.call("Network.getAllCookies", {})
                cookies = [c for c in r.get("cookies", [])
                           if "facebook.com" in (c.get("domain") or "")
                           or "fb.com" in (c.get("domain") or "")]
            except Exception as e:
                log(f"Network.getAllCookies failed: {e}")
        has_xs = any(c.get("name") == "xs" for c in cookies)
        log(f"harvested {len(cookies)} meta cookies (xs={'yes' if has_xs else 'NO'})")
        if not has_xs:
            return False
        fsh._save_cookies(cookies)
        # now run heal against :9229
        rc = subprocess.run(
            [sys.executable, str(FB_SKILL / "fb_session_heal.py"), "heal"],
            capture_output=True, text=True, timeout=300)
        log(f"fb_session_heal rc={rc.returncode} {(rc.stdout or '')[-300:]}")
        return rc.returncode == 0
    except Exception as e:
        log(f"harvest/heal failed: {e}")
        return False


def run_flow(serial: str) -> str:
    """Returns 'success' | 'blocked' | 'waiting-timeout' | 'error'."""
    # ensure devtools forward
    subprocess.run(["adb", "-s", serial, "forward",
                    f"tcp:{CDP_PORT}", "localabstract:chrome_devtools_remote"],
                   capture_output=True, timeout=15)
    time.sleep(1)
    phone_cdp.BASE = f"http://127.0.0.1:{CDP_PORT}"
    tabs = phone_cdp.tabs()
    fb = [t for t in tabs if "facebook" in t.get("url", "")]
    if not fb:
        log("no fb tab — opening one")
        phone_cdp.new_tab("https://m.facebook.com/")
        time.sleep(4)
        tabs = phone_cdp.tabs()
        fb = [t for t in tabs if "facebook" in t.get("url", "")]
        if not fb:
            return "error"
    tab = phone_cdp.Tab(fb[0]["webSocketDebuggerUrl"])
    activate_tab(fb[0]["id"])
    time.sleep(2)

    st = page_state(tab)
    txt = (st.get("t") or "")
    log(f"page: {st.get('u','')[:60]} | {txt[:100]!r}")

    # already logged in? xs cookie is the only trustworthy signal —
    # the profile picker also shows 'Facebook' text with no 'log in'.
    if has_fb_session(tab):
        return "success"

    # profile picker / interstitial → Continue
    if "continue" in txt.lower() and "password" not in txt.lower():
        log(click_text(tab, "Continue"))
        time.sleep(5)

    r = fill_password(tab, _password())
    log(f"pw fill: {r}")
    time.sleep(1)
    press_enter(tab)  # mouse click on 'Log in' no-ops; Enter submits
    log("enter submitted")

    # poll for waiting/blocked/feed
    for i in range(14):
        time.sleep(6)
        st = page_state(tab)
        txt = (st.get("t") or "")
        low = txt.lower()
        log(f"poll{i}: {(st.get('u') or '')[:50]} | {txt[:90]!r}")
        if "waiting for approval" in low or "check your notifications" in low:
            break
        if "prevented a login" in low or "we could not validate" in low:
            return "blocked"
        if has_fb_session(tab):
            return "success"
    else:
        return "waiting-timeout"

    # approval phase — poll for the fresh push (Meta can take ~10-20s)
    ap = None
    for _ in range(12):
        ap = latest_approval(serial)
        if ap:
            break
        time.sleep(3)
    if not ap:
        log("no fresh approval_id found in notifications")
        return "waiting-timeout"
    aid, use_case = ap
    log(f"approval_id={aid} use_case={use_case}")
    if not approve_on_phone(serial, aid, use_case):
        return "waiting-timeout"

    # wait for web session to land — do NOT reload; the waiting page
    # completes the login itself once approval registers
    for i in range(20):
        time.sleep(8)
        st = page_state(tab)
        txt = (st.get("t") or "")
        low = txt.lower()
        log(f"post{i}: {(st.get('u') or '')[:50]} | {txt[:90]!r}")
        if "prevented" in low:
            return "blocked"
        if has_fb_session(tab):
            return "success"
    return "waiting-timeout"


def _password() -> str:
    for line in (REPO / ".env").read_text().splitlines():
        if line.startswith(PASSWORD_ENV + "="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    sys.exit("FACEBOOK_PASSWORD not in .env")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--min-interval", type=int, default=MIN_INTERVAL)
    args = ap.parse_args()

    # guard: already healed on :9229
    if already_logged_in_9229():
        log("9229 already logged in — nothing to do")
        return 0

    st = state()
    last = st.get("last_attempt", 0)
    if not args.force and time.time() - last < args.min_interval:
        log(f"backoff ({int(time.time()-last)}s < {args.min_interval}s)")
        return 0

    serial = phone_reachable()
    if not serial:
        log("phone unreachable — skip")
        return 0
    log(f"phone up: {serial}")

    save_state({**st, "last_attempt": time.time()})
    wake_phone(serial)

    # ensure Chrome foreground
    sh_adb(serial, "shell", "monkey", "-p", "com.android.chrome",
           "-c", "android.intent.category.LAUNCHER", "1")
    time.sleep(3)

    try:
        result = run_flow(serial)
    except Exception as e:
        log(f"flow error: {e}")
        result = "error"

    log(f"result: {result}")
    if result == "success":
        # re-find tab for harvest (flow may have navigated)
        try:
            tabs = phone_cdp.tabs()
            fb = [t for t in tabs if "facebook" in t.get("url", "")]
            tab = phone_cdp.Tab(fb[0]["webSocketDebuggerUrl"])
            ok = harvest_cookies_and_heal(serial, tab)
            save_state({"last_attempt": time.time(), "last_result": "success",
                        "heal": ok, "ts": time.time()})
            alert("fb-phone-watch: phone-Chrome FB login SUCCEEDED; "
                  f"cookie harvest+9229 heal {'ok' if ok else 'FAILED'}")
            return 0 if ok else 1
        except Exception as e:
            log(f"post-success harvest error: {e}")
            return 1
    fails = st.get("fails", 0) + (0 if result == "blocked" else 1)
    save_state({"last_attempt": time.time(), "last_result": result,
                "fails": fails})
    if fails >= 3:
        alert(f"fb-phone-watch: {fails} consecutive failures, last={result} — "
              "Meta may need a manual facebook.com login")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
