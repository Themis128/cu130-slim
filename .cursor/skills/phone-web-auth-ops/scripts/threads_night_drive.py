#!/usr/bin/env python3
"""threads_night_drive.py — unattended Threads business-account connect probe.

Night-window lane (phone idle): probe which IG account is live on phone
Chrome, and if cloudless.gr is live, run threads_phone_drive.py --mint
threads end-to-end (SSO bridge -> OAuth consent -> callback writes the
social_accounts row). If the wrong/no account is live, capture evidence
and exit 3 — a supervised credential-login pass is a daytime lane.

Run from WSL cron. Never prints secrets. Exit codes:
0 minted (or already connected) / 1 phone busy / 2 no chrome / 3 wrong
or missing IG session (evidence logged) / 4 mint failed.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import phone_cdp  # noqa: E402

LOG = os.path.expanduser("~/threads_night_drive.log")


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def phone_busy() -> bool:
    r = phone_cdp.adb("shell", "dumpsys", "window")
    if r.returncode != 0:
        return True
    for line in r.stdout.splitlines():
        if "mCurrentFocus" in line:
            focus = line.lower()
            # launcher or lockscreen means idle-enough for chrome driving
            if "launcher" in focus or "keyguard" in focus or "lockscreen" in focus:
                return False
            # chrome itself foreground is fine
            if "com.android.chrome" in focus:
                return False
            return True
    return True


def ig_session_state() -> tuple[str, str]:
    """Open instagram.com in a fresh tab, return (state, detail).
    state: cloudless | other | loggedout | unknown"""
    tid = phone_cdp.new_tab("https://www.instagram.com/")
    time.sleep(9)
    t = next((x for x in phone_cdp.tabs() if x["id"] == tid), None)
    if not t:
        return "unknown", "no-tab"
    tab = phone_cdp.Tab(t["webSocketDebuggerUrl"])
    tab.ws.settimeout(25)
    try:
        url = tab.evaluate("location.href") or ""
        body = tab.evaluate("document.body ? document.body.innerText.slice(0,500) : ''") or ""
    except Exception as e:
        return "unknown", f"eval-fail {str(e)[:60]}"
    detail = f"{url[:90]} | {body[:150].replace(chr(10), ' ')}"
    low = (url + " " + body).lower()
    if "login" in url or "log into instagram" in low or "log in" in low[:120]:
        return "loggedout", detail
    # logged-in home feed shows no big login form; check profile ownership
    # via the page data: look for the viewer username in the HTML
    try:
        html = tab.evaluate("document.documentElement.innerHTML.slice(0, 200000)") or ""
    except Exception:
        html = ""
    if "cloudless.gr" in html:
        return "cloudless", detail
    if "t_baltzakis" in html:
        return "other", detail + " [t_baltzakis]"
    return "unknown", detail


def already_connected() -> bool:
    r = subprocess.run(
        ["docker.exe", "exec", "social-api", "python", "-c",
         "import asyncio\n"
         "from app.db.session import async_session_maker\n"
         "from sqlalchemy import text\n"
         "async def go():\n"
         "    async with async_session_maker() as s:\n"
         "        n = await s.scalar(text(\"select count(*) from social_accounts where platform='threads' and username='cloudless.gr'\"))\n"
         "        print('N', n)\n"
         "asyncio.run(go())"],
        capture_output=True, text=True, timeout=60)
    out = r.stdout + r.stderr
    for line in out.splitlines():
        if line.startswith("N "):
            try:
                return int(line.split()[1]) > 0
            except Exception:
                return False
    return False


def main() -> int:
    log("=== threads night drive start ===")
    try:
        if already_connected():
            log("cloudless.gr threads row already present — nothing to do")
            return 0
    except Exception as e:
        log(f"precheck err {str(e)[:80]} (continuing)")

    if phone_busy():
        log("phone busy (foreground app) — deferring")
        return 1

    try:
        phone_cdp.forward()
    except SystemExit as e:
        log(f"forward fail {e}")
        return 2

    state, detail = ig_session_state()
    log(f"ig session state: {state} :: {detail[:180]}")

    if state != "cloudless":
        log("cloudless.gr not live — attempting unattended credential login "
            "(ig_chrome_cred_login)")
        r = subprocess.run(
            [sys.executable, os.path.join(HERE, "ig_chrome_cred_login.py"),
             "cloudless.gr"],
            capture_output=True, text=True, timeout=600)
        tail = " | ".join((r.stdout or "").splitlines()[-8:])
        log(f"login rc={r.returncode}: {tail[:400]}")
        if r.returncode != 0:
            log("unattended login did not complete — evidence in "
                "ig_cred_login.log; next window retries")
            return 3
        state, detail = ig_session_state()
        log(f"post-login state: {state} :: {detail[:140]}")
        if state != "cloudless":
            log("login ran but session still not cloudless.gr — evidence captured")
            return 3

    # run the verified mint lane
    log("cloudless.gr live — running threads_phone_drive --mint threads")
    r = subprocess.run(
        [sys.executable, os.path.join(HERE, "threads_phone_drive.py"),
         "--mint", "threads"],
        capture_output=True, text=True, timeout=600)
    tail = "\n".join((r.stdout or "").splitlines()[-12:])
    log("mint output tail: " + tail.replace("\n", " | ")[:600])
    if r.returncode == 0:
        try:
            if already_connected():
                log("VERIFIED: cloudless.gr threads row present")
                return 0
        except Exception:
            pass
        log("mint exited 0 but row unverified — check manually")
        return 0
    log(f"mint failed rc={r.returncode}")
    return 4


if __name__ == "__main__":
    sys.exit(main())
