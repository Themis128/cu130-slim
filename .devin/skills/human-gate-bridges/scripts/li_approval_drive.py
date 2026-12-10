#!/usr/bin/env python3
"""li_approval_drive.py — fire a LinkedIn login on the sidecar and approve
the resulting device_approval "Was this you?" push on the Galaxy S22+
over ADB, end-to-end unattended.

LinkedIn's IN_APP_VALIDATION checkpoint (verified 2026-12-10): after
/login/start returns stage=device_approval, LinkedIn pushes a
"Was this you?" prompt to the signed-in mobile app within ~5 min. The
prompt arrives EITHER as a system notification (shade) OR inside the
LinkedIn app. This driver polls both surfaces via uiautomator and taps
the affirmative ("Yes, it's me" / "It was me" / approve-ish nodes).

    li_approval_drive.py            # full lane: login/start + approve
    li_approval_drive.py --watch 600 # only watch an already-fired attempt

Env: ANDROID_SERIAL (auto-detected from ~/.local/state/phone-adb-port +
`adb devices` when unset — the stale emulator-5554 entry must be skipped).
Never prints credentials; the sidecar does the login itself.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

SIDECAR = os.environ.get("LINKEDIN_SIDECAR_URL", "http://127.0.0.1:9225")
REPO = os.path.expanduser("~/cu130-slim")
ENV_FILE = os.path.join(REPO, ".env")
STATE_FILE = os.path.expanduser("~/.local/state/phone-adb-port")
APP_PKG = "com.linkedin.android"
LAUNCH = f"{APP_PKG}/.authenticator.LaunchActivityDefault"

# Nodes that mean "approve this sign-in". Order matters: check deny words
# are absent before tapping any of these.
APPROVE_RE = re.compile(
    r"yes,?\s*(it'?s|this was)\s*me|it was me|approve|confirm.*sign|"
    r"this was me|looks good|verify.*device", re.I)
DENY_RE = re.compile(r"no,?\s*it'?s not me|deny|not me|block|secure my account",
                     re.I)
LI_HINT_RE = re.compile(r"linkedin", re.I)


def env_val(key: str) -> str:
    try:
        for line in open(ENV_FILE):
            line = line.strip()
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return os.environ.get(key, "")


def post(path: str, payload: dict, timeout: int = 300) -> dict:
    req = urllib.request.Request(
        SIDECAR + path, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}", "body": e.read()[:300].decode("utf-8", "replace")}
    except Exception as e:
        return {"error": str(e)}


def find_serial() -> str | None:
    ser = os.environ.get("ANDROID_SERIAL")
    if ser:
        return ser
    # state file from adb_rearm.py
    try:
        st = json.load(open(STATE_FILE))
        if st.get("ip") and st.get("port"):
            cand = f"{st['ip']}:{st['port']}"
            if _adb_ok(cand):
                return cand
    except Exception:
        pass
    out = _adb("devices").stdout
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device" and "emulator" not in parts[0]:
            return parts[0]
    return None


def _adb(args: str, serial: str | None = None) -> subprocess.CompletedProcess:
    prefix = f"adb -s {serial} " if serial else "adb "
    return subprocess.run(prefix + args, shell=True,
                          capture_output=True, text=True, timeout=20)


def _adb_ok(serial: str) -> bool:
    r = _adb("shell echo ok", serial)
    return r.returncode == 0 and "ok" in r.stdout


def ui_nodes(serial: str) -> list[tuple[str, str]]:
    """[(text, bounds)] for every node with text/content-desc."""
    _adb("shell uiautomator dump /sdcard/ui.xml >/dev/null 2>&1; "
         "cat /sdcard/ui.xml", serial)
    # second call to actually read (first only dumps)
    r = _adb("shell cat /sdcard/ui.xml", serial)
    nodes = []
    for m in re.finditer(
            r'<node[^>]*?(?:text|content-desc)="([^"]+)"[^>]*?'
            r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', r.stdout):
        t, x1, y1, x2, y2 = m.groups()
        if t.strip():
            nodes.append((t.strip(), f"{x1},{y1},{x2},{y2}"))
    return nodes


def bounds_center(b: str) -> tuple[int, int]:
    x1, y1, x2, y2 = (int(v) for v in b.split(","))
    return (x1 + x2) // 2, (y1 + y2) // 2


def tap(serial: str, b: str) -> None:
    x, y = bounds_center(b)
    _adb(f"shell input tap {x} {y}", serial)


def shade_has_li_prompt(serial: str) -> tuple[str, str] | None:
    """Expand notification shade, look for a LinkedIn sign-in prompt."""
    _adb("shell cmd statusbar expand-notifications", serial)
    time.sleep(1.5)
    nodes = ui_nodes(serial)
    # collapse again regardless
    _adb("shell input keyevent KEYCODE_BACK", serial)
    texts = " | ".join(t for t, _ in nodes)
    if LI_HINT_RE.search(texts) and re.search(
            r"was this you|sign.?in|approve|it'?s me|verify", texts, re.I):
        for t, b in nodes:
            if APPROVE_RE.search(t) and not DENY_RE.search(t):
                return t, b
        # prompt body itself may be tappable — return its bounds
        for t, b in nodes:
            if LI_HINT_RE.search(t) and re.search(
                    r"was this you|sign.?in|approve", t, re.I):
                return t, b
    return None


def app_has_prompt(serial: str) -> tuple[str, str] | None:
    """Bring LinkedIn forward, dump, look for the approval surface."""
    _adb(f"shell am start -n {LAUNCH}", serial)
    time.sleep(3)
    nodes = ui_nodes(serial)
    # deny-check across the whole screen first
    alltext = " | ".join(t for t, _ in nodes)
    if DENY_RE.search(alltext) and not re.search(r"was this you", alltext, re.I):
        return ("__deny_only__", "")
    for t, b in nodes:
        if APPROVE_RE.search(t) and not DENY_RE.search(t):
            # require linkedin context nearby or a was-this-you header
            if re.search(r"was this you|sign.?in|linkedin", alltext, re.I):
                return t, b
    return None


def approve_once(serial: str) -> str:
    """One poll cycle: shade first (cheaper), then app. Returns outcome."""
    hit = shade_has_li_prompt(serial)
    if hit:
        t, b = hit
        if t == "__deny_only__":
            return "deny-surface-only"
        tap(serial, b)
        return f"shade-tap:{t[:40]}"
    hit = app_has_prompt(serial)
    if hit:
        t, b = hit
        if t == "__deny_only__":
            return "deny-surface-only"
        tap(serial, b)
        return f"app-tap:{t[:40]}"
    return "none"


def fire_login() -> dict:
    user, pw = env_val("LINKEDIN_EMAIL"), env_val("LINKEDIN_PASSWORD")
    if not (user and pw):
        sys.exit("LINKEDIN_EMAIL/LINKEDIN_PASSWORD not in .env")
    return post("/login/start", {"username": user, "password": pw,
                                 "method": "sms"}, timeout=300)


def main() -> int:
    watch_only = "--watch" in sys.argv
    watch_s = 600
    for i, a in enumerate(sys.argv):
        if a == "--watch" and i + 1 < len(sys.argv):
            watch_s = int(sys.argv[i + 1])

    serial = find_serial()
    if not serial:
        sys.exit("no ADB device — run phone-access/scripts/adb_rearm.py first")
    print("adb serial:", serial)

    if not watch_only:
        res = fire_login()
        print("login/start:", {k: v for k, v in res.items()
                               if k != "storage_state"})
        if res.get("logged_in"):
            print("LOGIN OK — no approval needed")
            return 0
        if res.get("stage") not in ("device_approval", "enter_code",
                                    "two_factor_required"):
            sys.exit(f"unexpected stage: {res.get('stage') or res}")

    # Approval window ~5 min per LinkedIn docs; poll every 8s.
    deadline = time.time() + watch_s
    while time.time() < deadline:
        outcome = approve_once(serial)
        print(time.strftime("%H:%M:%S"), "->", outcome)
        if outcome.startswith(("shade-tap", "app-tap")):
            # give LinkedIn a moment, then verify session
            time.sleep(10)
            sess = json.loads(urllib.request.urlopen(
                SIDECAR + "/session", timeout=120).read())
            print("session after approve:",
                  {k: sess.get(k) for k in ("logged_in", "status", "url")})
            return 0 if sess.get("logged_in") else 1
        if outcome == "deny-surface-only":
            print("deny-only surface — NOT tapping (would block the login)")
        time.sleep(8)
    print("timed out — no approval prompt appeared on the phone")
    return 1


if __name__ == "__main__":
    sys.exit(main())
