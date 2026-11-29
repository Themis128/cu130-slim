#!/usr/bin/env python3
"""Drive the X/Twitter two-step login through the browser-novnc bridge.

Usage:
    python3 scripts/twitter_browser_login.py [username]

Reads TWITTER_LOGIN_USERNAME / TWITTER_LOGIN_PASSWORD (and the account
handle as fallback username) from .env. Pauses celery-beat first so the
messenger pollers can't hijack the shared browser mid-login, and unpauses
it afterwards.

X login quirks encoded here (verified Sept 2026):
- x.com/login redirects to /i/jf/onboarding/web?mode=login — that funnel IS
  the login page.
- Enter the USERNAME handle, not the email — an email routes into the
  signup funnel ("Email signups are only allowed on the apps").
- Two steps: username -> Continue -> password -> Continue. Do not fill the
  password on step 1.
- Click the *visible* Continue via real mouse events — the page renders
  duplicate hidden buttons and JS .click() is untrusted.
- Extra gates use input[name=challenge_response] (verified 2026-11-29):
  knowledge_check "enter your Username" can sit between username and
  password; an email-OTP screen follows password on fresh fingerprints.
  The OTP is pulled from Gmail (devin/secrets gmail-token.json lane).
- On success the extracted auth_token/ct0 are written back to .env as
  X_WEB_AUTH_TOKEN / X_WEB_CT0 — recreate the publishing services to
  pick them up.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BRIDGE = "http://localhost:9223"
ROOT = Path(__file__).resolve().parent.parent

# X inserts extra gates mid-login (seen 2026-11-29, both use the same
# input[name=challenge_response] field):
# - knowledge_check: "Confirm your account — enter Username" after step 1
# - email OTP: "We sent you a verification code" to the Gmail after step 2
GMAIL_SECRETS = ("/mnt/c/Users/tbaltzakis/AppData/Roaming/devin/secrets/"
                 "gmail-token.json")
GMAIL_KEYS = ("/mnt/c/Users/tbaltzakis/AppData/Roaming/devin/secrets/"
              "gcp-oauth.keys.json")
CODE_RE = re.compile(r"\b(\d{6})\b")


def gmail_x_code(since_epoch: float = 0) -> str | None:
    """Newest X verification code from the Gmail mailbox (same lane as
    credential-reset-ops' gmail_code). `newer_than:10m` keeps stale codes
    from earlier flows out."""
    try:
        import datetime
        import urllib.parse
        tok = json.load(open(GMAIL_SECRETS))
        keys = json.load(open(GMAIL_KEYS))["installed"]
        r = urllib.request.urlopen(urllib.request.Request(
            "https://oauth2.googleapis.com/token",
            data=urllib.parse.urlencode({
                "client_id": keys["client_id"],
                "client_secret": keys["client_secret"],
                "refresh_token": tok["refresh_token"],
                "grant_type": "refresh_token"}).encode()))
        at = json.loads(r.read())["access_token"]
        q = ("from:(x.com OR twitter.com OR twittermail.com) "
             "subject:(code OR verification OR confirm OR \"log in\") "
             "newer_than:10m")
        if since_epoch:
            q += " after:" + datetime.datetime.fromtimestamp(
                since_epoch).strftime("%Y/%m/%d")
        r = urllib.request.urlopen(urllib.request.Request(
            "https://gmail.googleapis.com/gmail/v1/users/me/messages"
            f"?q={urllib.parse.quote(q)}&maxResults=3",
            headers={"Authorization": "Bearer " + at}))
        for m in json.loads(r.read()).get("messages", []):
            r = urllib.request.urlopen(urllib.request.Request(
                "https://gmail.googleapis.com/gmail/v1/users/me/messages/"
                f"{m['id']}?format=full",
                headers={"Authorization": "Bearer " + at}))
            hit = CODE_RE.search(json.dumps(json.loads(r.read())))
            if hit:
                return hit.group(1)
    except Exception as e:
        print(f"gmail poll err: {e}", file=sys.stderr)
    return None


def challenge_kind() -> str | None:
    """Detect the challenge_response gate and classify it:
    'username' (knowledge_check confirm-username) or 'code' (email OTP)."""
    st = evaluate("""(() => {
        const inp = document.querySelector('input[name=challenge_response]');
        if (!inp) return null;
        const t = document.body.innerText.toLowerCase();
        const kind = /username|confirm your account|unusual activity/.test(t)
            ? 'username'
            : /verification|sent.*code|check your email|enter.*code/.test(t)
                ? 'code' : 'unknown';
        return {kind, t: t.slice(0, 200)};
    })()""")
    if isinstance(st, dict):
        return st.get("kind")
    return None


def fill_challenge(value: str) -> bool:
    r = post("/session/fill", {
        "selector": "input[name=challenge_response]", "value": value})
    return not r.get("error")


def handle_challenge(username: str) -> bool:
    """If a challenge_response gate is on screen, resolve it and click
    Continue. Returns True when a gate was handled (caller should re-poll).
    'username' gates are answered from .env; 'code' gates poll Gmail."""
    kind = challenge_kind()
    if not kind:
        return False
    if kind == "username":
        print("knowledge_check gate — confirming username")
        fill_challenge(username)
    elif kind == "code":
        print("email-OTP gate — polling Gmail for the code")
        for _ in range(30):
            code = gmail_x_code()
            if code:
                print(f"got code from Gmail")
                fill_challenge(code)
                break
            time.sleep(4)
        else:
            print("no code arrived within 2 min")
            return False
    else:
        print("unknown challenge_response gate — leaving it")
        return False
    time.sleep(1)
    click_continue()
    time.sleep(2)
    return True


def write_env_tokens() -> bool:
    """Persist the extracted web session into .env (X_WEB_AUTH_TOKEN/CT0)
    so the tweety/x_web provider picks it up on next container recreate."""
    res = post("/session/extract", {})
    cookies = res.get("cookies") or res
    vals = {}
    if isinstance(cookies, list):
        for c in cookies:
            if c.get("name") in ("auth_token", "ct0"):
                vals[c["name"]] = c["value"]
    elif isinstance(cookies, dict):
        vals = {k: cookies[k] for k in ("auth_token", "ct0") if k in cookies}
    if "auth_token" not in vals:
        print(f"extract returned no auth_token: {str(res)[:200]}",
              file=sys.stderr)
        return False
    env_path = ROOT / ".env"
    lines = env_path.read_text().splitlines()
    mapping = {"X_WEB_AUTH_TOKEN": vals["auth_token"],
               "X_WEB_CT0": vals.get("ct0", "")}
    seen = set()
    out = []
    for ln in lines:
        m = re.match(r"^([A-Z0-9_]+)=", ln)
        if m and m.group(1) in mapping and mapping[m.group(1)]:
            out.append(f"{m.group(1)}={mapping[m.group(1)]}")
            seen.add(m.group(1))
        else:
            out.append(ln)
    for k, v in mapping.items():
        if k not in seen and v:
            out.append(f"{k}={v}")
    backup = ROOT / ".env.bak-xweb"
    backup.write_text(env_path.read_text())
    env_path.write_text("\n".join(out) + "\n")
    print(f".env updated (backup {backup.name}) — recreate publishing "
          "services to pick up the fresh session")
    return True


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for line in (ROOT / ".env").read_text().splitlines():
        m = re.match(r"^([A-Z0-9_]+)=(.*)$", line.strip())
        if m:
            env[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return env


def post(path: str, body: dict) -> dict:
    req = urllib.request.Request(
        BRIDGE + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "X-Platform": "twitter"},
    )
    try:
        return json.loads(urllib.request.urlopen(req, timeout=90).read())
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}: {e.read().decode()[:300]}"}


def evaluate(expr: str):
    return post("/session/evaluate", {"expression": expr}).get("result")


def pause_beat(paused: bool) -> None:
    cmd = "pause" if paused else "unpause"
    subprocess.run(
        ["docker", "compose", cmd, "celery-beat"],
        cwd=ROOT,
        capture_output=True,
    )


def click_continue() -> bool:
    res = evaluate(
        """(() => {
            const labels = ['Continue', 'Next', 'Log in', 'Sign in',
                            'Συνέχεια', 'Σύνδεση', 'Επόμενο'];
            const els = [...document.querySelectorAll('button,[role=button],input[type=submit]')]
            const c = els.find(e => {
                const t = (e.innerText || e.value || '').trim()
                return labels.includes(t) && e.offsetParent !== null
            })
            if (!c) return {found: false};
            const b = c.getBoundingClientRect()
            return {found: true, x: b.x + b.width / 2, y: b.y + b.height / 2}
        })()"""
    )
    if not isinstance(res, dict) or not res.get("found"):
        return False
    post("/session/mouse-click", {"x": res["x"], "y": res["y"]})
    return True


def main() -> int:
    env = load_env()
    username = (
        (sys.argv[1] if len(sys.argv) > 1 else "")
        or env.get("TWITTER_LOGIN_USERNAME")
        or env.get("TWITTER_LOGIN_EMAIL")
        or "TBaltzakis"
    ).lstrip("@")
    password = env.get("TWITTER_LOGIN_PASSWORD", "")
    if not password:
        print("TWITTER_LOGIN_PASSWORD missing from .env", file=sys.stderr)
        return 1

    print("Pausing celery-beat (stops browser-hijacking pollers)...")
    pause_beat(True)
    try:
        print(post("/session/start", {"platform": "twitter", "force": True}))
        time.sleep(8)
        post("/session/navigate", {"url": "https://x.com/i/flow/login"})
        time.sleep(8)

        deadline = time.time() + 120
        while time.time() < deadline:
            if evaluate("() => !!document.querySelector('input[name=username_or_email]')"):
                break
            time.sleep(1)
        else:
            print("login form never rendered")
            return 1

        post("/session/fill", {"selector": "input[name=username_or_email]", "value": username})
        time.sleep(1.5)
        if not click_continue():
            print("Continue button not found (step 1)")
            return 1

        filled = False
        while time.time() < deadline:
            state = evaluate(
                """(() => ({
                    pwReady: !![...document.querySelectorAll('input[name=password]')]
                        .find(i => !i.disabled && i.offsetParent !== null),
                    arkose: !!document.querySelector('iframe[src*=arkose],[id*=arkose]'),
                    err: document.body.innerText.includes('password you entered is incorrect'),
                }))()"""
            )
            if isinstance(state, dict):
                if state.get("arkose"):
                    print("arkose captcha — log in manually via http://localhost:6080/vnc.html")
                    return 2
                if state.get("err"):
                    print("x.com rejected the password — update TWITTER_LOGIN_PASSWORD in .env")
                    return 1
                if state.get("pwReady"):
                    post("/session/fill", {"selector": "input[name=password]", "value": password})
                    filled = True
                    break
            # knowledge_check gate can sit between username and password
            if handle_challenge(username):
                continue
            time.sleep(1)
        if not filled:
            print("password step never rendered")
            return 1

        time.sleep(1.5)
        if not click_continue():
            print("Continue button not found (step 2)")
            return 1

        while time.time() < deadline:
            state = evaluate(
                "() => ({url: location.href, loggedIn: !!document.querySelector("
                "'[data-testid=SideNav_AccountSwitcher_Button]')})"
            )
            if isinstance(state, dict) and state.get("loggedIn"):
                print(f"LOGGED IN — {state.get('url')}")
                write_env_tokens()
                return 0
            if handle_challenge(username):
                continue
            time.sleep(2)
        print("login did not complete before timeout")
        return 1
    finally:
        print("Resuming celery-beat...")
        pause_beat(False)


if __name__ == "__main__":
    sys.exit(main())
