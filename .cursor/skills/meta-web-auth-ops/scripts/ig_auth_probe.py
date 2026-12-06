#!/usr/bin/env python3
"""ig_auth_probe.py — one-shot classifier for the IG web-auth lane.

Answers the question "which IG web-login lane is actually open?" without
 Guessing: reports the live bridge session identity, DB-vs-live account
truth for instagram/threads, and (opt-in) runs the real credential+TOTP
login probe per username, classifying Meta's error_type.

Run inside social-api (needs secret store + bridge + /app/scripts):

    ig_auth_probe.py                 # status only (no login attempts)
    ig_auth_probe.py --login         # + real login probe for known users
    ig_auth_probe.py --login cloudless.gr t_baltzakis

Classification of a login probe result:
  authenticated         -> web session lane OPEN for that user
  two_factor_required   -> password accepted; TOTP/OTP lane applies
  FakeIncorrectPassword -> PER-ACCOUNT gate (checkpoint/suspension) —
                           NOT a credential problem when another user
                           under the same Meta Account authenticates
  checkpoint/other      -> human gate; see meta-account-lock-ops

Exit 0 always for `status`; for --login, 0 if every probed user
authenticated, 3 otherwise.
"""
import contextlib
import io
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, "/app")

import ig_session_heal as heal  # noqa: E402


def bridge_identity() -> str:
    """Which IG profile is live on the shared bridge right now."""
    try:
        heal.ensure_session()
        expr = (
            "JSON.stringify({url:location.href.slice(0,60),"
            "me:[...document.querySelectorAll('a[href^=\"/\"]')]"
            ".map(a=>a.getAttribute('href'))"
            ".filter(h=>/^\\/[A-Za-z0-9_.]+\\/$/.test(h)).slice(0,4)})"
        )
        rr = heal.bridge("/session/evaluate", {"expression": expr})
        res = json.loads(rr.get("result") or "{}")
        me = next((h.strip("/") for h in res.get("me", [])
                   if h.strip("/") not in ("explore", "reels", "direct")), "?")
        return f"{me} @ {res.get('url','?')}"
    except Exception as e:  # noqa: BLE001
        return f"bridge unreachable: {e}"


def account_truth(platform: str) -> str:
    try:
        r = subprocess.run(
            ["python3", "/app/scripts/account_truth.py", "--platform", platform],
            capture_output=True, text=True, timeout=120)
        lines = [l for l in (r.stdout + r.stderr).splitlines()
                 if l.strip() and not l.startswith(("platform", "---", "counts"))]
        return "\n".join("  " + l for l in lines) or "  (no rows)"
    except Exception as e:  # noqa: BLE001
        return f"  account_truth unavailable: {e}"


def login_probe(user: str) -> tuple[int, str]:
    """Run heal.seed() for `user`, capture + classify its login response."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = heal.seed(user)
    out = buf.getvalue()
    verdict = "unknown"
    for line in out.splitlines():
        if line.startswith("login response:") or line.startswith("2fa response:"):
            try:
                res = json.loads(line.split(":", 1)[1].strip())
            except Exception:
                continue
            if res.get("authenticated"):
                verdict = "authenticated"
            elif res.get("two_factor_required"):
                verdict = "two_factor_required"
            elif res.get("error_type") == "FakeIncorrectPassword":
                verdict = "FakeIncorrectPassword (per-account gate)"
            elif res.get("error_type"):
                verdict = f"error_type={res['error_type']}"
    if rc == 0:
        verdict = "authenticated"
    elif verdict == "unknown":
        verdict = f"incomplete rc={rc}"
    return rc, f"{user}: rc={rc} verdict={verdict}"


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    do_login = "--login" in sys.argv
    users = args or ["t_baltzakis", "cloudless.gr"]

    print("== bridge session ==")
    print(" ", bridge_identity())
    print("== account_truth instagram ==")
    print(account_truth("instagram"))
    print("== account_truth threads ==")
    print(account_truth("threads"))

    if not do_login:
        print("\n(status only — pass --login to run real credential probes)")
        return 0

    print("\n== login probes ==")
    bad = 0
    for u in users:
        rc, msg = login_probe(u)
        print(" ", msg)
        bad += rc != 0
    return 3 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
