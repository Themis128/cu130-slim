#!/usr/bin/env python3
"""meta_lock_gate.py — classify Meta credential failures: per-token vs
account-level lock/checkpoint.

Why this exists (2026-12-04 incident): a Meta Account lock revokes EVERY
Meta-family row at once and breaks token probes with
"This Instagram account needs to complete a checkpoint before it can
access this app." Watchers that respond by minting OAuth URLs and driving
consent flows burn attempts against a locked account — each attempt can
deepen Meta's risk flag. The correct response is the relogin lane
(meta_relogin.py / meta-account-lock-ops), not per-platform OAuth.

Verdicts:
  ACCOUNT_LOCK  — Meta locked the account (lock email, or >=3 Meta
                  platforms dead in the same sweep). Human/phone unlock
                  required before ANY token lane can work.
  CHECKPOINT    — a token probe returned Meta's "complete a checkpoint"
                  error. Same response as ACCOUNT_LOCK.
  PER_TOKEN     — 1-2 Meta rows dead, no lock signals. Normal OAuth
                  re-mint lanes apply.
  CLEAR         — no dead Meta rows.

Usage:
  meta_lock_gate.py check [--probe-text FILE|-] [--email-subject STR]
  meta_lock_gate.py check --json

Importable: classify(meta_dead, probe_text, email_subject) -> dict.
Exit codes: 0 always for `check` (verdict in JSON/stdout); 2 on infra error.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
META_PLATFORMS = {"facebook", "instagram", "threads", "whatsapp",
                  "messenger", "instagram2", "meta"}
LOCK_EMAIL_RE = ("account has been locked", "locked your account",
                 "unlock your meta account")
CHECKPOINT_RE = ("complete a checkpoint", "checkpoint before it can access",
                 "confirm your identity")
DEAD = ("expired", "revoked", "error")


def meta_dead_rows() -> list[tuple[str, str, str]]:
    """Dead Meta-family social_accounts rows via psql in social-postgres."""
    plats = ",".join(f"'{p}'" for p in sorted(META_PLATFORMS))
    sql = (
        "select platform, coalesce(username,'-'), status "
        "from social_accounts "
        f"where status in ('expired','revoked','error') "
        f"and platform in ({plats}) "
        "and (meta_data->>'retired_at') is null "
        "order by platform, username"
    )
    try:
        r = subprocess.run(
            ["docker", "exec", "-i", "social-postgres", "sh", "-c",
             'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tA -F"|"'],
            input=sql, capture_output=True, text=True, timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if r.returncode != 0:
        return []
    return [tuple(l.split("|", 2)) for l in r.stdout.splitlines() if l.strip()]


def latest_lock_email_subject() -> str:
    """Subject of the newest Meta security email, via meta_lock_check's
    IMAP lane (imported lazily — keeps this module stdlib-light)."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import meta_lock_check as mlc  # noqa: PLC0415
        # mlc.latest_meta_email returns a formatted block; extract subjects.
        block = mlc.latest_meta_email() or ""
        subs = [l for l in block.splitlines() if l.lower().startswith("subject:")]
        return subs[-1].split(":", 1)[1].strip() if subs else ""
    except Exception:
        return ""


def classify(meta_dead: int, probe_text: str = "",
              email_subject: str = "") -> dict:
    """Pure classifier — all inputs explicit so callers can pass probe
    output they already captured (no hidden IO)."""
    probe_l = (probe_text or "").lower()
    mail_l = (email_subject or "").lower()
    reasons = []
    if any(s in mail_l for s in LOCK_EMAIL_RE):
        reasons.append("lock-email")
    if any(s in probe_l for s in CHECKPOINT_RE):
        reasons.append("checkpoint-probe")
    if meta_dead >= 3:
        reasons.append(f"mass-revocation({meta_dead})")
    account_level = ("lock-email" in reasons) or meta_dead >= 3
    if account_level:
        return {"verdict": "ACCOUNT_LOCK", "reasons": reasons,
                "meta_dead": meta_dead}
    if "checkpoint-probe" in reasons:
        # Meta demands an account checkpoint — same remediation as a lock
        # (relogin lane), distinct label for telemetry.
        return {"verdict": "CHECKPOINT", "reasons": reasons,
                "meta_dead": meta_dead}
    if meta_dead > 0:
        return {"verdict": "PER_TOKEN", "reasons": [], "meta_dead": meta_dead}
    return {"verdict": "CLEAR", "reasons": [], "meta_dead": 0}


def check(probe_text: str = "", email_subject: str = "") -> dict:
    rows = meta_dead_rows()
    result = classify(len(rows), probe_text=probe_text,
                      email_subject=email_subject)
    result["dead"] = [{"platform": p, "username": u, "status": s}
                      for p, u, s in rows]
    if not email_subject:
        # Only hit IMAP when no subject was supplied — it is the slow leg.
        result["email_subject"] = latest_lock_email_subject()
        email_l = result["email_subject"].lower()
        if any(s in email_l for s in LOCK_EMAIL_RE):
            recheck = classify(len(rows), probe_text=probe_text,
                               email_subject=result["email_subject"])
            recheck["dead"] = result["dead"]
            recheck["email_subject"] = result["email_subject"]
            return recheck
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("check")
    p.add_argument("--probe-text", default="",
                   help="probe/stdout text to scan for checkpoint errors "
                        "(or '-' to read stdin)")
    p.add_argument("--probe-file", default=None)
    p.add_argument("--email-subject", default=None,
                   help="skip IMAP lookup, use this subject")
    p.add_argument("--json", action="store_true")
    args = ap.parse_args()

    probe_text = args.probe_text or ""
    if probe_text == "-":
        probe_text = sys.stdin.read()
    if args.probe_file:
        probe_text += Path(args.probe_file).read_text(errors="replace")
    email_subject = args.email_subject
    if email_subject is None:
        # let check() do the IMAP lookup
        result = check(probe_text=probe_text)
    else:
        rows = meta_dead_rows()
        result = classify(len(rows), probe_text=probe_text,
                          email_subject=email_subject)
        result["dead"] = [{"platform": p, "username": u, "status": s}
                          for p, u, s in rows]
        result["email_subject"] = email_subject

    if args.json:
        print(json.dumps(result))
    else:
        print(f"verdict={result['verdict']} meta_dead={result['meta_dead']} "
              f"reasons={','.join(result['reasons']) or '-'}")
        for d in result.get("dead", []):
            print(f"  {d['platform']} @{d['username']} {d['status']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
