#!/usr/bin/env python3
"""Passwordless Facebook login via Meta's emailed recovery code.

Drives the :9229 debug Chrome through:
    /login/identify -> "Get code via email" -> /recover/code -> submit ->
    device-approval gate (push to the user's trusted phone) or logged-in.

The recovery code is read straight from the mailbox over
`ssh omv-ha 'sudo doveadm ...'` — no manual copy needed.

Gotchas burned in from live runs (see SKILL.md):
  * Meta re-issues the SAME code for every send inside one recovery
    session — a "stale" bounce usually means the submit failed, not the
    code. Only treat the code as dead when the page literally says so.
  * The ws connection DIES on every navigation — reconnect + re-query
    the target each step.
  * React inputs need the native value setter + `input` event; JS
    `.click()` no-ops on Meta buttons — use Input.dispatchMouseEvent
    after scrollIntoView({block:'center'}).
  * The 2FA "check your notifications" gate cannot be driven — a human
    must tap approve on the trusted phone (or pick "Try another way").

Usage (from WSL on the user's host):
  python3 fb_recover_drive.py status     # where is the FB tab now
  python3 fb_recover_drive.py drive      # run the whole code lane
  python3 fb_recover_drive.py code 78354608   # fill+submit a known code

Env:
  FB_CDP      CDP base URL (default http://192.168.96.1:9229)
  MAIL_SSH    ssh host for doveadm (default omv-ha)
  MAIL_USER   mailbox user (default tbaltzakis@cloudless.gr)
  FB_LOGIN_ID find-account identifier (default 306977777838 - the phone
              bound to the FB-holding Meta Account; gmail maps elsewhere)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request

CDP = os.environ.get("FB_CDP", "http://192.168.96.1:9229")
MAIL_SSH = os.environ.get("MAIL_SSH", "omv-ha")
MAIL_USER = os.environ.get("MAIL_USER", "tbaltzakis@cloudless.gr")
# Account identifier for the find-account search — the FB profile lives on
# the Meta Account bound to the phone, NOT the gmail (gmail resolves to a
# different Meta Account with no FB profile; verified 2026-11-27/29).
IDENT = os.environ.get("FB_LOGIN_ID", "306977777838")

_id = [0]
_ws = None


def _tab() -> dict | None:
    for t in json.load(urllib.request.urlopen(f"{CDP}/json/list", timeout=10)):
        host = urllib.parse.urlparse(t["url"]).hostname or ""
        if t["type"] == "page" and (
            host == "facebook.com" or host.endswith(".facebook.com")
        ):
            return t
    return None


def _conn() -> None:
    global _ws
    import websocket  # websocket-client

    t = _tab()
    if not t:
        raise SystemExit("no facebook tab on CDP — open facebook.com in the debug chrome")
    _ws = websocket.create_connection(
        t["webSocketDebuggerUrl"], suppress_origin=True, timeout=30
    )


def _reconn() -> None:
    global _ws
    try:
        _ws.close()
    except Exception:
        pass
    time.sleep(1)
    _conn()


def _call(method: str, params: dict | None = None) -> dict:
    _id[0] += 1
    _ws.send(json.dumps({"id": _id[0], "method": method, "params": params or {}}))
    while True:
        msg = json.loads(_ws.recv())
        if msg.get("id") == _id[0]:
            return msg.get("result", {})


def _ev(expr: str):
    return (
        _call("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        .get("result", {})
        .get("value")
    )


def _click_label(label: str) -> dict | None:
    """Center of the button carrying exactly `label`; clicks it with real mouse events."""
    box = _ev(
        """(function(){const b=[...document.querySelectorAll(
        'div[role=button],button,input[type=submit]')].find(
        b=>/^%s$/.test((b.innerText||b.value||'').trim())); if(!b)return null;
        b.scrollIntoView({block:'center'});
        const r=b.getBoundingClientRect();
        return {x:r.x+r.width/2,y:r.y+r.height/2}})()"""
        % label
    )
    if not box:
        return None
    for t in ("mousePressed", "mouseReleased"):
        _call(
            "Input.dispatchMouseEvent",
            {
                "type": t,
                "x": box["x"],
                "y": box["y"],
                "button": "left",
                "clickCount": 1,
            },
        )
    return box


def _key_enter_label(label: str) -> bool:
    """Keyboard fallback: focus the element labelled `label` and send real
    Enter. The /recover/initiate Meta-Account picker accepts Enter on a
    focused role=button when mouse clicks land inert (2026-11-29)."""
    ok = _ev(
        """(function(){const b=[...document.querySelectorAll(
        'div[role=button],button,a,[role=link],input[type=submit]')].find(
        b=>/^%s$/.test((b.innerText||b.value||'').trim())); if(!b)return false;
        b.focus(); return document.activeElement===b})()"""
        % label
    )
    if not ok:
        return False
    for tp in ("rawKeyDown", "char", "keyUp"):
        p = {"type": tp, "key": "Enter", "code": "Enter",
             "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13}
        if tp == "char":
            p["text"] = "\r"
        _call("Input.dispatchKeyEvent", p)
    return True


def _activate(label: str) -> bool:
    """Click then keyboard-fallback for inert-click SPA surfaces."""
    return bool(_click_label(label)) or _key_enter_label(label)


def _fill(selector_js: str, value: str) -> bool:
    return bool(
        _ev(
            """(function(){const inp=%s; if(!inp)return false;
            inp.scrollIntoView({block:'center'});
            const s=Object.getOwnPropertyDescriptor(
              window.HTMLInputElement.prototype,'value').set;
            s.call(inp,'%s');
            inp.dispatchEvent(new Event('input',{bubbles:true}));
            inp.dispatchEvent(new Event('change',{bubbles:true}));
            return inp.value==='%s'})()"""
            % (selector_js, value, value)
        )
    )


def _page() -> tuple[str, str]:
    return (
        _ev("location.href") or "",
        (_ev("document.body.innerText") or "")[:600],
    )


def _select_email_lane() -> None:
    _ev(
        """(function(){const t=[...document.querySelectorAll('*')].find(
        e=>e.innerText==='Get code via email');
        if(t)t.closest('label,div[role=button],div').click(); return 'ok'})()"""
    )


def _mail_uids(since: str = "15min") -> list[int]:
    try:
        out = subprocess.run(
            [
                "ssh",
                "-o",
                "ConnectTimeout=8",
                MAIL_SSH,
                f"sudo doveadm search -u {MAIL_USER} mailbox INBOX "
                f"SINCE {since} 2>/dev/null | tail -6",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        ).stdout
    except (subprocess.TimeoutExpired, OSError):
        return []
    return [int(u) for u in re.findall(r"(\d+)\s*$", out.strip(), re.M)]


def _mail_codes(uid: int) -> list[str]:
    try:
        body = subprocess.run(
            [
                "ssh",
                "-o",
                "ConnectTimeout=8",
                MAIL_SSH,
                f"sudo doveadm fetch -u {MAIL_USER} body mailbox INBOX "
                f"uid {uid} 2>/dev/null | grep -oE '[0-9]{{8}}' | head -2",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        ).stdout
    except (subprocess.TimeoutExpired, OSError):
        return []
    return re.findall(r"\d{8}", body)


def newest_mail_code(baseline_uid: int, poll_s: int = 90) -> str | None:
    """First 8-digit code in a mail with uid > baseline_uid (i.e. arrived
    after this run requested the email). Old codes in older mail are
    ignored — Meta re-uses codes, so same-string ≠ same mail."""
    deadline = time.time() + poll_s
    while time.time() < deadline:
        for uid in sorted(u for u in _mail_uids() if u > baseline_uid):
            codes = _mail_codes(uid)
            if codes:
                return codes[0]
        time.sleep(6)
    return None


def submit_code(code: str) -> None:
    if not _fill(
        "document.querySelector('input[name=code],input[autocomplete=one-time-code],"
        "input[type=text],input[type=tel]')",
        code,
    ):
        raise SystemExit("no code input on page — not on the confirm step?")
    time.sleep(1)
    if not _click_label("Continue"):
        raise SystemExit("no Continue button")
    time.sleep(8)
    _reconn()


def cmd_drive() -> None:
    _conn()
    url, text = _page()
    if "recover" not in url and "identify" not in url:
        _call("Page.navigate", {"url": "https://www.facebook.com/login/identify"})
        time.sleep(6)
        _reconn()
        url, text = _page()
    # Cold start: the identify page asks WHO to recover before offering
    # the email lane. Fill the account identifier and submit the search.
    if "identify" in url or (
        "Find your account" in text or "email address or mobile number" in text
    ):
        if not _fill(
            "document.querySelector('input[name=email],input[type=email],"
            "input[type=text]')",
            IDENT,
        ):
            raise SystemExit(f"no identify input: {url} | {text[:120]}")
        if not (_click_label("Search") or _click_label("Continue")
                or _key_enter_label("Continue")):
            raise SystemExit("no Search/Continue button on identify page")
        time.sleep(6)
        _reconn()
        url, text = _page()
    # Meta-Account picker gate (verified 2026-11-29): after identify the
    # /recover/initiate page offers "Continue with password" plus the
    # "No longer have access to these?" link that leads to the code lane.
    # The password option routes into the anti-retry-flagged password
    # submit — always take the no-access link.
    if "No longer have access to these?" in text:
        clicked = _click_label("No longer have access to these?")
        keyed = _key_enter_label("No longer have access to these?")
        if not (clicked or keyed):
            raise SystemExit("recover picker link not clickable")
        time.sleep(6)
        _reconn()
        url, text = _page()
    # Baseline uid is only meaningful if WE request the email this run —
    # if the code page is already open, the code may already be delivered,
    # so any code in the mailbox counts.
    baseline = 0
    if "Get code via email" in text:
        baseline = max(_mail_uids() or [0])
        _select_email_lane()
        time.sleep(1)
        _click_label("Continue")
        time.sleep(6)
        _reconn()
    url, text = _page()
    if "Enter code" not in text:
        raise SystemExit(f"did not reach code page: {url} | {text[:120]}")
    print("code page reached — polling mailbox", file=sys.stderr)
    code = newest_mail_code(baseline)
    if not code:
        raise SystemExit("no code arrived in mailbox within timeout")
    print(f"entering code {code}", file=sys.stderr)
    submit_code(code)
    cmd_status()


def cmd_status() -> None:
    _conn()
    url, text = _page()
    state = "unknown"
    if "notifications on another device" in text:
        state = "waiting-device-approval (human: tap approve on the trusted phone)"
    elif "Enter code" in text:
        state = "on-code-page (code rejected or not submitted)"
    elif "Set a new password" in text or "new password" in text.lower():
        state = "password-reset page (recovery accepted)"
    elif url.rstrip("/") in ("https://www.facebook.com", "https://m.facebook.com"):
        if ("on your mind" in text or "Create a post" in text
                or "Stories" in text):
            state = "logged-in (run fb_session_heal.py capture)"
        else:
            state = "profile-picker / logged-out"
    print(f"url: {url[:150]}\nstate: {state}\ntext: {text[:300]}")


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "status":
        cmd_status()
    elif cmd == "drive":
        cmd_drive()
    elif cmd == "code" and len(sys.argv) > 2:
        _conn()
        submit_code(sys.argv[2])
        cmd_status()
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
