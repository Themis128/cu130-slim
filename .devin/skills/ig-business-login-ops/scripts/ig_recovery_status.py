#!/usr/bin/env python3
"""ig_recovery_status.py — one-command truth for Instagram credential lanes.

Answers "where does IG recovery actually stand" without touching any
browser or phone: per social_accounts row it classifies the lane
(refreshable / needs-remint / person-active), counts remaining
META_BACKUP_CODES one-time codes, and checks TOTP secret presence.

Read-only. Run inside WSL; DB access via docker exec social-postgres,
secrets via docker exec social-api (same pattern as
ig_oauth_2fa_drive.api_secret_codes).

    ig_recovery_status.py           # human-readable report
    ig_recovery_status.py --json    # machine-readable
"""

import json
import subprocess
import sys

PSQL = ["docker", "exec", "social-postgres", "psql", "-U", "social_user",
        "social_automation", "-t", "-A", "-F", "|", "-c"]


def _psql(sql: str) -> list[list[str]]:
    out = subprocess.run(PSQL + [sql], capture_output=True, text=True,
                         timeout=30).stdout
    return [l.split("|") for l in out.splitlines() if l.strip()]


def _api_secret(key: str):
    script = (
        "import asyncio,json\n"
        "from sqlalchemy import text\n"
        "from app.db.session import async_session_maker\n"
        "from app.services.secret_store import decrypt_secret\n"
        "async def go():\n"
        "    async with async_session_maker() as db:\n"
        "        r=await db.execute(text(\"select value from social_secrets where key='" + key + "'\"))\n"
        "        v=r.scalar()\n"
        "    print(json.dumps(decrypt_secret(v) if v else None))\n"
        "asyncio.run(go())\n")
    out = subprocess.run(["docker", "exec", "-i", "social-api", "python", "-"],
                         input=script, capture_output=True, text=True,
                         timeout=60).stdout
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith(('"', "[", "null")):
            try:
                return json.loads(line)
            except Exception:
                pass
    return None


def classify(row: list[str]) -> str:
    _id, username, account_type, status, token_exp = row
    if status == "active":
        return "active"
    if status == "revoked":
        return "needs-remint (OAuth re-auth drive)"
    if status == "expired":
        return "refresh-or-remint (weekly beat may heal)"
    return f"{status} — inspect"


def main() -> int:
    rows = _psql(
        "select id::text, username, account_type, status, "
        "coalesce(to_char(token_expires_at,'YYYY-MM-DD'),'-') "
        "from social_accounts where platform='instagram' "
        "order by username, account_type")
    codes_raw = _api_secret("META_BACKUP_CODES")
    try:
        codes = json.loads(codes_raw) if isinstance(codes_raw, str) else (codes_raw or [])
    except Exception:
        codes = []
    totp_ig = bool(_api_secret("INSTAGRAM_TOTP_SECRET_T_BALTZAKIS")
                   or _api_secret("INSTAGRAM_TOTP_SECRET"))

    report = {"accounts": [], "backup_codes_remaining": len(codes),
              "totp_secret_present": totp_ig}
    print("== Instagram account lanes ==")
    for r in rows:
        if len(r) < 5:
            continue
        lane = classify(r)
        report["accounts"].append(
            {"username": r[1], "type": r[2], "status": r[3],
             "token_expires": r[4], "lane": lane})
        print(f"  {r[1]:<14} {r[2]:<9} {r[3]:<8} exp={r[4]:<10} -> {lane}")
    print(f"== Recovery material ==")
    print(f"  META_BACKUP_CODES remaining: {len(codes)}"
          + ("  WARNING: <4 left" if len(codes) < 4 else ""))
    print(f"  INSTAGRAM_TOTP_SECRET(_T_BALTZAKIS): {'present' if totp_ig else 'MISSING'}")
    if "--json" in sys.argv:
        print(json.dumps(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
