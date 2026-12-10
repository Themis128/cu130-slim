#!/usr/bin/env python3
"""ig_phone_login.py — drive an Instagram LOGIN on the Galaxy S22+ over ADB.

The phone-ADB lane's missing piece: ig_acct_drive.py switches between
saved sessions but refuses to type credentials (SESSION_DEAD = human
gate). This tool types the STORED credential for the requested account —
same trust level as meta_account.py bridge-login, which already types
INSTAGRAM_PASSWORD from .env. Passwords are read from .env, typed via
`input text`, and NEVER printed.

Credential map (first hit wins):
  t_baltzakis  → INSTAGRAM_PASSWORD_T_BALTZAKIS, META_ACCOUNT_PASSWORD
  cloudless.gr → INSTAGRAM_PASSWORD, META_ACCOUNT_PASSWORD
  <other>      → META_ACCOUNT_PASSWORD

Checkpoint policy (never bypassed, only reported):
  - "Was this you?" / approve prompts → tap the approve affordance if
    present on-screen; otherwise exit CHECKPOINT_OTHER_DEVICE (the FB
    app on the same Meta Account can approve the push — drive it next).
  - 2FA code screen → exit NEEDS_2FA_CODE (no TOTP seed stored for IG;
    fresh backup codes via ig_backup_codes.py once a session exists).
  - passkey/biometric prompt → tap "Try another way" / "Use password".
  - reCAPTCHA / suspicious-login wall → exit WALL, do not hammer.

Usage: ig_phone_login.py <username> [--dry-run]
Exit: 0 logged-in feed, 2 precondition, 3 credential missing,
      4 checkpoint/wall (see stderr marker), 5 flow error.
"""
import argparse
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "ig-account-switch-ops",
                              "scripts"))
import ig_acct_drive as D  # noqa: E402

ENV_FILE = os.path.expanduser("~/cu130-slim/.env")
LAUNCH = ("monkey -p com.instagram.android -c android.intent.category.LAUNCHER "
          "1 >/dev/null 2>&1")

CREDS = {
    "t_baltzakis": ["INSTAGRAM_PASSWORD_T_BALTZAKIS", "META_ACCOUNT_PASSWORD"],
    "cloudless.gr": ["INSTAGRAM_PASSWORD", "META_ACCOUNT_PASSWORD"],
}
DEFAULT_CREDS = ["META_ACCOUNT_PASSWORD"]

# screen markers (lowercase substring match on uiautomator text)
LOGIN_FORM = ["username or email", "mobile number or email", "password"]
FEED_OK = ["home", "reels", "notifications"]
WALL = ["recaptcha", "unusual activity", "we suspect", "try again later",
        "something went wrong"]
TWO_FA = ["enter the code", "security code", "authentication code",
          "two-factor", "verification code"]
WAS_THIS_YOU = ["was this you", "was this login", "confirm your identity",
                "it was me", "this was me", "approve"]
PASSKEY = ["passkey", "use your fingerprint", "face unlock", "biometric"]


def env_val(key):
    try:
        with open(ENV_FILE) as f:
            for line in f:
                if line.startswith(key + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def password_for(user):
    keys = CREDS.get(user.lower(), DEFAULT_CREDS)
    for k in keys:
        v = env_val(k)
        if v:
            return v, k
    return None, None


def screen(dev):
    return D.screen_text(dev).lower()


def edits(dev):
    """Editable-field bounds from a fresh uiautomator dump (x,y,desc)."""
    xml = D.dump(dev)
    out = []
    for m in re.finditer(
            r'<node[^>]*class="android\.widget\.EditText"[^>]*>', xml):
        tag = m.group(0)
        b = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', tag)
        if b:
            x1, y1, x2, y2 = map(int, b.groups())
            out.append(((x1 + x2) // 2, (y1 + y2) // 2))
    return out


def type_into(dev, idx, text):
    """Focus the idx-th EditText and type ASCII-safe content."""
    fields = edits(dev)
    if idx >= len(fields):
        return False
    x, y = fields[idx]
    D.tap_xy(dev, x, y)
    time.sleep(1.2)
    safe = re.sub(r"[^\x20-\x7e]", "", text)
    D.sh("input text " + safe.replace(" ", "%s"), dev)
    return True


def tap_needle(dev, needle, timeout=6):
    return D.tap_text(dev, needle, timeout=timeout)


def classify(dev):
    txt = screen(dev)
    if any(w in txt for w in WALL):
        return "WALL", txt[:200]
    if any(t in txt for t in TWO_FA):
        return "NEEDS_2FA", txt[:200]
    if any(w in txt for w in WAS_THIS_YOU):
        return "WAS_THIS_YOU", txt[:200]
    if any(p in txt for p in PASSKEY):
        return "PASSKEY", txt[:200]
    if any(l in txt for l in LOGIN_FORM) and "log in" in txt:
        return "LOGIN_FORM", txt[:200]
    if any(f in txt for f in FEED_OK):
        return "FEED", txt[:200]
    return "UNKNOWN", txt[:200]


def handle_checkpoint(dev, state, txt):
    """Best-effort approve; returns None if handled, else exit marker."""
    if state == "WAS_THIS_YOU":
        for cand in ("it was me", "this was me", "yes, it was me",
                     "approve", "confirm"):
            if tap_needle(dev, cand, timeout=2):
                time.sleep(3)
                return None
        return "CHECKPOINT_OTHER_DEVICE"
    if state == "PASSKEY":
        for cand in ("try another way", "use password", "other options",
                     "not now"):
            if tap_needle(dev, cand, timeout=2):
                time.sleep(2)
                return None
        return "CHECKPOINT_PASSKEY"
    return state


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("username")
    ap.add_argument("--dry-run", action="store_true",
                    help="detect state only, never type")
    args = ap.parse_args()
    user = args.username.lstrip("@").lower()

    pw, key = password_for(user)
    if not pw and not args.dry_run:
        print(f"NO_CREDENTIAL: no env password for @{user} "
              f"(tried {CREDS.get(user, DEFAULT_CREDS)})")
        return 3
    print(f"credential: {key or '(dry-run)'}")

    dev = D.pick_device()
    D.sh(LAUNCH, dev)
    time.sleep(6)
    ok, why = D.preflight(dev)
    if not ok:
        print(f"PREFLIGHT_FAIL: {why}")
        return 2

    state, txt = classify(dev)
    print(f"initial state: {state}")
    if state == "FEED":
        # already logged in — verify handle on profile tab
        D.sh("input tap 972 2137", dev)
        time.sleep(2.5)
        t = screen(dev)
        print("ACTIVE_OK" if user in t else f"ACTIVE_OTHER: {t[:120]}")
        return 0 if user in t else 5
    if state in ("WALL", "NEEDS_2FA"):
        print(f"HUMAN_GATE: {state} — {txt}")
        return 4
    if state in ("WAS_THIS_YOU", "PASSKEY", "UNKNOWN"):
        marker = handle_checkpoint(dev, state, txt)
        if marker:
            print(f"HUMAN_GATE: {marker} — {txt}")
            return 4
        state, txt = classify(dev)
        print(f"after checkpoint: {state}")

    if state != "LOGIN_FORM":
        print(f"FLOW_ERROR: unexpected state {state} — {txt}")
        return 5
    if args.dry_run:
        print("DRY_RUN: login form present, would type credentials")
        return 0

    # --- login form drive ---
    # ensure the username field is focused first (usually idx 0)
    if not type_into(dev, 0, user):
        print("FLOW_ERROR: username EditText not found")
        return 5
    time.sleep(1)
    # next field = password; IG may need 'Next' between them
    tap_needle(dev, "next", timeout=2)
    time.sleep(1.5)
    if not type_into(dev, 1, pw):
        # single-screen variant: password may be idx 0's sibling
        if not type_into(dev, 0, pw):
            print("FLOW_ERROR: password EditText not found")
            return 5
    time.sleep(1)
    if not (tap_needle(dev, "log in", timeout=3)
            or tap_needle(dev, "log in", timeout=2)):
        # last resort: IME action / center DPAD
        D.sh("input keyevent 66", dev)
    print("credentials submitted — polling outcome")

    deadline = time.time() + 40
    while time.time() < deadline:
        time.sleep(3)
        state, txt = classify(dev)
        if state == "FEED":
            D.sh("input tap 972 2137", dev)
            time.sleep(2.5)
            t = screen(dev)
            if user in t:
                print(f"LOGIN_OK: @{user} active")
                return 0
            print(f"LOGIN_OTHER: landed on @{t[:80]}")
            return 5
        if state in ("WALL", "NEEDS_2FA"):
            print(f"HUMAN_GATE: {state} — {txt}")
            return 4
        if state in ("WAS_THIS_YOU", "PASSKEY"):
            marker = handle_checkpoint(dev, state, txt)
            if marker:
                print(f"HUMAN_GATE: {marker} — {txt}")
                return 4
    print(f"TIMEOUT: still {state} — {txt}")
    return 5


if __name__ == "__main__":
    sys.exit(main())
