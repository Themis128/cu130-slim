#!/usr/bin/env python3
"""report_fanout.py — which teams generate report emails, and why.

Every per-team report (daily digest, strategy brief, monetization, ops
verification) iterates `select(Team)` and emails DIGEST_EMAIL_TO once per
team that passes its gate:

  daily digest   (slack_digest.py): connected_accounts > 0 or impressions_24h > 0
  strategy brief (strategy_report.py): >= 1 social_account with status='active'
  monetization   similar active-account gate

So DUPLICATE report emails to the same mailbox almost always mean a
second team with >= 1 active account — typically an E2E/test team that
picked up a real account connection. Run on the repo host:

    python3 .devin/skills/report-delivery-ops/scripts/report_fanout.py

Prints each team's active-account count (the gate input) and flags
suspected duplicate binds: the same platform account_id connected under
more than one team — the exact cause fixed 2026-12-03 (same TikTok
account under both real teams). Fix = revoke the dup row:

    UPDATE social_accounts SET status='revoked' WHERE id='<dup row id>';
"""
import json
import os
import subprocess
import sys

SQL_TEAMS = """
SELECT t.name, left(t.id::text,8), u.email,
       (SELECT count(*) FROM social_accounts sa WHERE sa.team_id=t.id) connected,
       (SELECT count(*) FROM social_accounts sa WHERE sa.team_id=t.id AND sa.status='active') active,
       (SELECT count(*) FROM posts p WHERE p.team_id=t.id) posts
FROM teams t JOIN users u ON u.id=t.owner_id
ORDER BY active DESC, connected DESC;
"""

SQL_DUPES = """
SELECT platform, account_id, count(DISTINCT team_id) teams,
       string_agg(DISTINCT t.name || ':' || sa.status, ' | ')
FROM social_accounts sa JOIN teams t ON t.id=sa.team_id
GROUP BY platform, account_id
HAVING count(DISTINCT team_id) > 1;
"""

SQL_DUPES_ACTIVE = """
SELECT sa.id, platform, account_id, t.name, sa.status
FROM social_accounts sa JOIN teams t ON t.id=sa.team_id
WHERE sa.status='active' AND (platform, account_id) IN (
  SELECT platform, account_id FROM social_accounts
  WHERE status='active' GROUP BY platform, account_id
  HAVING count(DISTINCT team_id) > 1);
"""


def psql(sql: str) -> str:
    env = dict(os.environ)
    env.update(kv.split("=", 1) for kv in os.popen(
        "grep -E '^SOCIAL_POSTGRES_(USER|DB)=' /home/tbaltzakis/cu130-slim/.env").read().splitlines()
        if "=" in kv)
    r = subprocess.run(
        ["docker", "exec", "social-postgres", "psql", "-U", env["SOCIAL_POSTGRES_USER"],
         "-d", env["SOCIAL_POSTGRES_DB"], "-c", sql],
        capture_output=True, text=True, timeout=30)
    return r.stdout + r.stderr


def main() -> int:
    print("=== teams (gate inputs) ===")
    print(psql(SQL_TEAMS))
    print("=== same platform account_id under multiple teams (all statuses) ===")
    out = psql(SQL_DUPES)
    print(out)
    print("=== active duplicate binds (the report-fanout cause) ===")
    act = psql(SQL_DUPES_ACTIVE)
    print(act)
    if "(0 rows)" in act:
        print("no ACTIVE duplicate binds — duplicate reports would need another cause")
    else:
        print("ACTION: revoke the row under the non-canonical team:")
        print("  UPDATE social_accounts SET status='revoked' WHERE id='<dup row id>';")
    return 0


if __name__ == "__main__":
    sys.exit(main())
