#!/usr/bin/env python3
"""meta_cred_rotate.py — propagate a rotated Meta Account password.

The unified Gmail Meta Account password (owner-set, never generated
by us) is mirrored across FIVE secret-store keys — when the owner
rotates it, all five must converge in one pass or heals/logins
silently diverge (the 2026-11-22 drift incident):

    META_ACCOUNT_PASSWORD        canonical name
    FACEBOOK_PASSWORD            FB surfaces + sidecar-relogin
    FB_PASSWORD                  FB mirror
    INSTAGRAM_PASSWORD_T_BALTZAKIS  IG t_baltzakis Meta-cred mirror
    THREADS_PASSWORD             Threads Meta-cred mirror

NOT included — deliberately divergent since 2026-12-04:
    INSTAGRAM_PASSWORD = cloudless.gr's *IG-native* credential
    (<redacted-ig-native-password>, recovered via GPM autofill; Meta password is REJECTED
    for cloudless.gr on every IG surface — see meta-account-ops).

Writes go through cred_set.py (canonical POST /api/v1/secrets/{key}
-> D1 -> Postgres -> /app/.env + host .env mirror realign + parity
verify). Never pass the secret as an argv value — shell history.

Usage:
    meta_cred_rotate.py                 # prompts once (getpass)
    meta_cred_rotate.py --value-stdin   # reads from stdin
    meta_cred_rotate.py --audit-only    # drift report, no writes

Exit 0 = all five converged / 1 = a write failed / 2 = usage.
"""
from __future__ import annotations

import getpass
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CRED_SET = HERE / "cred_set.py"
CRED_AUDIT = HERE / "cred_audit.py"

META_KEYS = [
    "META_ACCOUNT_PASSWORD",
    "FACEBOOK_PASSWORD",
    "FB_PASSWORD",
    "INSTAGRAM_PASSWORD_T_BALTZAKIS",
    "THREADS_PASSWORD",
]


def main() -> int:
    audit_only = "--audit-only" in sys.argv
    use_stdin = "--value-stdin" in sys.argv
    if audit_only:
        return subprocess.run([sys.executable, str(CRED_AUDIT),
                               *[k for k in META_KEYS]]).returncode

    value = (sys.stdin.read().rstrip("\n") if use_stdin
             else getpass.getpass("new Meta Account password: "))
    if not value:
        print("empty value — aborting", file=sys.stderr)
        return 2

    failed = []
    for key in META_KEYS:
        r = subprocess.run([sys.executable, str(CRED_SET), key,
                            "--value-stdin",
                            "--desc", "Meta Account password rotation"],
                           input=value, capture_output=True, text=True,
                           timeout=120)
        tail = (r.stdout + r.stderr).strip().splitlines()
        print(f"{key}: {'OK' if r.returncode == 0 else 'FAIL'}"
              + (f" — {tail[-1]}" if r.returncode and tail else ""))
        if r.returncode != 0:
            failed.append(key)

    if failed:
        print("failed keys:", ", ".join(failed), file=sys.stderr)
        return 1
    print("all Meta password mirrors converged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
