#!/usr/bin/env python3
"""Thin IG business-growth session orchestrator for @cloudless.gr.

Coordinates the two compliant lanes without replacing either:

1. backend official-Graph lane — seeds niche candidates into the existing
   engagement pipeline; official API likes are then scored/capped/audited by
   SocialAuto (`scripts/ig_growth_orchestrator.py` inside social-api).
2. phone lane — optional, explicitly bounded follow/follow-back acts through
   `ig_phone_engage.py` after verifying the active IG identity.

Dry-run is the default. Use --execute to seed candidates and/or perform the
phone acts requested by the numeric flags.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
ACCT_DRIVER = ROOT / ".cursor/skills/ig-account-switch-ops/scripts/ig_acct_drive.py"
PHONE_ENGAGE = ROOT / ".cursor/skills/instagram-engagement/scripts/ig_phone_engage.py"
PHONE_ADB_LIKE = ROOT / ".cursor/skills/instagram-engagement/scripts/ig_phone_adb_like.py"
BACKEND_CMD = ["python3", "/app/scripts/ig_growth_orchestrator.py"]


def run(cmd: list[str], *, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, check=False)


def backend_seed(args: argparse.Namespace) -> dict:
    inner = list(BACKEND_CMD)
    if args.execute:
        inner.append("--execute")
    else:
        inner.append("--dry-run")
    if args.hashtags:
        inner += ["--hashtags", args.hashtags]
    if args.accounts:
        inner += ["--accounts", args.accounts]
    inner += ["--per-hashtag", str(args.per_hashtag), "--per-account", str(args.per_account)]
    proc = run(["docker", "exec", "-e", "DEBUG=false", "social-api", *inner], timeout=240)
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        payload = {"status": "error", "stdout": proc.stdout[-1000:], "stderr": proc.stderr[-1000:]}
    payload["returncode"] = proc.returncode
    return payload


def verify_identity() -> dict:
    if not ACCT_DRIVER.exists():
        return {"ok": False, "reason": f"missing {ACCT_DRIVER}"}
    proc = run([sys.executable, str(ACCT_DRIVER), "account"], timeout=60)
    text = proc.stdout + proc.stderr
    return {
        "ok": proc.returncode == 0 and "cloudless.gr" in text,
        "returncode": proc.returncode,
        "output": text[-1200:],
    }


def phone_acts(args: argparse.Namespace) -> dict:
    requested = args.follow_backs or args.follows or args.likes or args.comments
    if not requested:
        return {"skipped": "no phone acts requested"}
    if not args.execute:
        return {"skipped": "dry-run", "requested": requested}
    identity = verify_identity()
    if not identity["ok"]:
        return {"blocked": "active IG identity is not verified as cloudless.gr", "identity": identity}
    like_only = args.likes and not (args.follow_backs or args.follows or args.comments)
    driver = PHONE_ADB_LIKE if like_only else PHONE_ENGAGE
    cmd = [sys.executable, str(driver), "--serial", args.serial, "--likes", str(args.likes), "--max-seconds", str(args.max_seconds)]
    if not like_only:
        cmd += ["--follow-backs", str(args.follow_backs), "--follows", str(args.follows), "--comments", str(args.comments)]
    if args.comment_text and not like_only:
        cmd += ["--comment-text", args.comment_text]
    proc = run(cmd, timeout=args.max_seconds + 180)
    return {"returncode": proc.returncode, "stdout": proc.stdout[-2500:], "stderr": proc.stderr[-1200:]}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--execute", action="store_true", help="seed candidates and perform requested phone acts")
    ap.add_argument("--hashtags", default="", help="comma list passed to backend orchestrator")
    ap.add_argument("--accounts", default="", help="comma list of adjacent accounts for business_discovery")
    ap.add_argument("--per-hashtag", type=int, default=5)
    ap.add_argument("--per-account", type=int, default=3)
    ap.add_argument("--follow-backs", type=int, default=0)
    ap.add_argument("--follows", type=int, default=0)
    ap.add_argument("--likes", type=int, default=0)
    ap.add_argument("--comments", type=int, default=0)
    ap.add_argument("--comment-text", default="")
    ap.add_argument("--max-seconds", type=int, default=600)
    ap.add_argument("--serial", default="100.84.31.85:42289")
    ap.add_argument("--skip-backend", action="store_true")
    args = ap.parse_args()

    result = {"mode": "execute" if args.execute else "dry-run"}
    if not args.skip_backend:
        result["backend"] = backend_seed(args)
    result["phone"] = phone_acts(args)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    backend_bad = result.get("backend", {}).get("returncode", 0) not in (0, None)
    phone_bad = bool(result.get("phone", {}).get("blocked")) or result.get("phone", {}).get("returncode", 0) not in (0, None)
    return 1 if backend_bad or phone_bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
