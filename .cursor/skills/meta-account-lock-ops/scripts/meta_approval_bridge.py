#!/usr/bin/env python3
"""meta_approval_bridge.py — close Meta's number-match device approval.

When a fresh Meta login (web browser, sidecar, IG app) reaches the
"Check your other device — tap <NN> to verify it's you" gate, the
approving screen lives on the phone's logged-in Facebook/Instagram app:
"is this you trying to log in?" with three number tiles. Approving means
tapping the tile matching the number shown on the LOGIN page — a wrong
tap counts as "not me" and deepens Meta's risk flag, so this tool always
reads the offered tiles and only taps on an exact match.

Commands:

  poll                      Dump the phone's current approval surface:
                            which screen, offered numbers, attempt meta.
  match <NN>                Open the newest login-approval surface on the
                            phone and tap the tile equal to <NN>.
  read-number [--cdp BASE]  Read the number shown on a CDP-driven web
                            login page ("tap 91 to verify it's you").
  watch [--cdp BASE]        Full bridge: poll the web login page for its
                            number, then drive the phone to approve it.

  --cdp BASE   CDP base URL (default: the :9229 debug-Chrome candidates).
  --adb SERIAL Force an ADB serial (default: auto-pick like
               phone_fb_approve — env > 100.x tailnet > first device).

Verified 2026-12-01: :9229 www.facebook.com credential login -> web page
showed "tap 91", phone FB app offered 04/43/07/91-style tiles, match
tapped 91. Meta may still respond "We prevented a login" when the
attempt is risk-flagged — that is a Meta-side rejection, not a wrong
tap; back off instead of retry-storming.
"""
import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

# Reuse the proven ADB helpers (serial pick, dumpsys notifications,
# uiautomator dump, bounds parsing) — same cross-skill pattern as
# fb_session_heal -> li_session_heal.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]
                     / "phone-2fa-ops" / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]
                     / "linkedin-portal-gates-ops" / "scripts"))

import phone_fb_approve as ph  # noqa: E402

KATANA = "com.facebook.katana"
INSTAGRAM = "com.instagram.android"

NUM_RE = re.compile(r"^\d{2}$")
# "Open the notification on your other device, then tap 91 to verify"
PAGE_NUM_RE = re.compile(r"tap\s+(\d{1,3})\s+to\s+verify", re.I)
PAGE_WAIT_RE = re.compile(
    r"check your other device|waiting for approval", re.I)


def sh(serial, *args, timeout=30):
    return subprocess.run(
        [ph.ADB, "-s", serial] + list(args),
        capture_output=True, text=True, timeout=timeout).stdout


def dump_ui(serial):
    sh(serial, "shell", "uiautomator dump", timeout=45)
    try:
        return sh(serial, "shell", "cat", "/sdcard/window_dump.xml",
                  timeout=45)
    except Exception:
        return ""


def nodes_with_bounds(xml):
    """(text, cx, cy) for every node carrying a bounds attr."""
    out = []
    for m in re.finditer(
            r'text="([^"]*)"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
            xml):
        t, x1, y1, x2, y2 = m.groups()
        out.append((t, (int(x1) + int(x2)) // 2,
                   (int(y1) + int(y2)) // 2,
                   int(x1), int(y1), int(x2), int(y2)))
    return out


def tap(serial, x, y):
    sh(serial, "shell", "input", "tap", str(x), str(y), timeout=15)


def classify(xml):
    """What approval-relevant screen is the phone showing?"""
    if re.search(r"is this you trying to log in", xml, re.I):
        return "approve-number"
    if re.search(r"we prevented a login", xml, re.I):
        return "prevented"
    if re.search(r"someone'?s trying to log in", xml, re.I):
        return "notif-list"
    return "other"


def offered_numbers(xml):
    """Number tiles on the approve screen (2-digit nodes, same-ish row)."""
    nums = [(t, x, y) for t, x, y, *_ in nodes_with_bounds(xml)
            if NUM_RE.match(t)]
    return nums


def open_approval(serial, app=KATANA):
    """Bring up the newest 'trying to log in' approval screen.

    Order: the fb://approve_from_another_device deep-link (approval_id
    from dumpsys notification — opens the exact attempt, no roulette),
    then the FB-app notifications tab, then the shade."""
    aids = ph.find_approvals()
    if aids:
        aid = aids[0][0]
        print(f"approval_id={aid}")
        sh(serial, "shell", "am", "start",
           f"fb://approve_from_another_device/open?"
           f"approval_id={aid}&use_case=two_factor", timeout=20)
        time.sleep(5)
        xml = dump_ui(serial)
        cls = classify(xml)
        if cls != "other":
            return xml, cls
    # Fallback: FB app -> notifications tab -> newest "trying to log in".
    sh(serial, "shell", "monkey", "-p", app,
       "-c", "android.intent.category.LAUNCHER", "1", timeout=20)
    time.sleep(5)
    xml = dump_ui(serial)
    cls = classify(xml)
    if cls == "approve-number":
        return xml, cls
    # Try the shade first (cheapest path when the notif exists).
    sh(serial, "shell", "cmd", "statusbar", "expand-notifications",
       timeout=15)
    time.sleep(3)
    xml = dump_ui(serial)
    for t, x, y, *_ in nodes_with_bounds(xml):
        if re.search(r"trying to log into? (facebook|your meta)|"
                     r"trying to log in", t, re.I):
            tap(serial, x, y)
            time.sleep(5)
            xml = dump_ui(serial)
            return xml, classify(xml)
    # Fallback: FB app -> notifications tab -> newest "trying to log in".
    sh(serial, "shell", "monkey", "-p", app,
       "-c", "android.intent.category.LAUNCHER", "1", timeout=20)
    time.sleep(4)
    xml = dump_ui(serial)
    for t, x, y, *_ in nodes_with_bounds(xml):
        if re.search(r"notifications?", t, re.I) and y > 1800:
            tap(serial, x, y)
            break
    time.sleep(4)
    xml = dump_ui(serial)
    for t, x, y, *_ in nodes_with_bounds(xml):
        if re.search(r"trying to log in", t, re.I):
            tap(serial, x, y)
            time.sleep(5)
            xml = dump_ui(serial)
            return xml, classify(xml)
    return xml, classify(xml)


def cmd_poll(args):
    serial = ph._pick_serial("")
    print(f"serial={serial}")
    xml = dump_ui(serial)
    cls = classify(xml)
    print(f"screen={cls}")
    if cls == "approve-number":
        print("offered:", [(t, x, y) for t, x, y in offered_numbers(xml)])
        meta = [t for t, *_ in nodes_with_bounds(xml)
                if re.search(r"login attempt from|today at", t, re.I)]
        print("attempt:", meta[:2])
    if cls == "notif-list":
        pend = [t for t, *_ in nodes_with_bounds(xml)
                if re.search(r"trying to log in", t, re.I)]
        print("pending:", pend[:3])


def cmd_match(args):
    serial = ph._pick_serial("")
    want = f"{int(args.number):02d}"
    xml, cls = open_approval(serial)
    print(f"screen={cls}")
    if cls == "prevented":
        print("BLOCKED: Meta prevented this login (risk-flagged attempt) "
              "— back off, do not retry-storm.")
        return 2
    if cls != "approve-number":
        print("no approval surface found")
        return 1
    nums = offered_numbers(xml)
    print("offered:", [(t, x, y) for t, x, y in nums])
    for t, x, y in nums:
        if t == want:
            tap(serial, x, y)
            time.sleep(4)
            xml = dump_ui(serial)
            cls = classify(xml)
            print(f"after-tap screen={cls}")
            if cls == "prevented":
                print("Meta prevented the login anyway — risk flag.")
                return 2
            print("approved")
            return 0
    print(f"REFUSE: {want} not among {[t for t, _, _ in nums]} — "
          "do not guess; the page and app are out of sync.")
    return 1


def _cdp_eval(base_url, expr):
    """Eval JS against a login surface. Two transports:

    - bridge (browser-novnc / engagement-browser): POST {base}/session/evaluate
    - raw CDP (:9229, phone Chrome fwd): {base}/json -> websocket Runtime.eval
    Bridge is tried first when {base}/json does not answer."""
    import urllib.request
    try:
        r = urllib.request.Request(
            base_url + "/session/evaluate",
            data=json.dumps({"expression": expr}).encode(),
            headers={"Content-Type": "application/json"})
        res = json.load(urllib.request.urlopen(r, timeout=20))
        if "result" in res:
            return res["result"]
    except Exception:
        pass
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]
                         / "linkedin-portal-gates-ops" / "scripts"))
    from li_session_heal import CDP
    tabs = json.load(urllib.request.urlopen(base_url + "/json",
                                            timeout=10))
    tgt = None
    for t in tabs:
        if t.get("type") == "page" and re.search(
                r"facebook\.com|instagram\.com|meta\.com",
                t.get("url", "")):
            tgt = t
            break
    if tgt is None:
        for t in tabs:
            if t.get("type") == "page":
                tgt = t
                break
    if tgt is None:
        return None
    c = CDP(tgt["webSocketDebuggerUrl"])
    try:
        return c.eval(expr)
    finally:
        c.close()


def cmd_read_number(args):
    base = args.cdp or _default_cdp()
    try:
        body = _cdp_eval(
            base,
            "document.body ? document.body.innerText.slice(0,2000) : ''")
    except Exception as e:
        print(f"surface unreachable: {e}")
        return 1
    if not body:
        print("no body (cdp unreachable or empty page)")
        return 1
    m = PAGE_NUM_RE.search(str(body))
    if m:
        print(m.group(1))
        return 0
    if PAGE_WAIT_RE.search(str(body)):
        print("waiting-for-approval (no number rendered yet)")
        return 3
    print("no-approval-gate")
    return 1


OFFICE_HOST = "100.83.120.93"  # Windows debug-Chrome host (tailnet)


def _default_cdp():
    for b in ("http://localhost:9229",
              f"http://{OFFICE_HOST}:9229",
              "http://localhost:9222"):
        try:
            import urllib.request
            urllib.request.urlopen(b + "/json/version", timeout=4)
            return b
        except Exception:
            continue
    return f"http://{OFFICE_HOST}:9229"


def cmd_watch(args):
    base = args.cdp or _default_cdp()
    serial = ph._pick_serial("")
    print(f"watching {base} + serial {serial}")
    for _ in range(args.rounds):
        try:
            body = _cdp_eval(
                base, "document.body ? "
                      "document.body.innerText.slice(0,2000) : ''")
        except Exception:
            body = None
        if body:
            m = PAGE_NUM_RE.search(str(body))
            if m:
                print(f"page shows number {m.group(1)} — approving")
                args.number = m.group(1)
                return cmd_match(args)
            try:
                ck = str(_cdp_eval(base, "document.cookie") or "")
            except Exception:
                ck = ""
            if "c_user=" in ck and "xs=" in ck:
                print("session live (c_user+xs) — no approval needed")
                return 0
        time.sleep(args.interval)
    print("no approval gate appeared within the watch window")
    return 1


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cdp", default=None,
                    help="CDP base URL (default: first live of "
                         ":9229 localhost, WSL-host :9229, :9222)")
    ap.add_argument("--adb-serial", default=None,
                    help="ADB serial override")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("poll")
    p = sub.add_parser("match")
    p.add_argument("number")
    sub.add_parser("read-number")
    p = sub.add_parser("watch")
    p.add_argument("--interval", type=float, default=5.0)
    p.add_argument("--rounds", type=int, default=60)
    args = ap.parse_args()
    if args.adb_serial:
        import os
        os.environ["ADB_SERIAL"] = args.adb_serial
    return {"poll": cmd_poll, "match": cmd_match,
            "read-number": cmd_read_number,
            "watch": cmd_watch}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
