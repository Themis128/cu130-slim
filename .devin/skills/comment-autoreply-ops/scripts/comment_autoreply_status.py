#!/usr/bin/env python3
"""comment_autoreply_status — one-shot dashboard for the comment-reply lanes.

Reports, without touching anything:
  1. Kill-switch state   — COMMENT_AUTOREPLY_* env in deploy/socialauto-standalone/.env
  2. Sweep activity      — analytics_events rows with event_type='comment_autoreply'
                           grouped by platform + meta_data->>'outcome' (7d + last sweep)
  3. Gated-queue seeds   — engagement_actions pending_human_gate rows carrying
                           meta_data.reply_to_comment (the opt-in social_community lane)
  4. Hourly cap headroom — replies in the last hour vs COMMENT_AUTOREPLY_MAX_PER_HOUR

Runs from WSL against the social-postgres container. Read-only.

Usage:
    python3 comment_autoreply_status.py            # full dashboard
    python3 comment_autoreply_status.py --json     # machine-readable
"""

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(os.environ.get("CU130_SLIM", Path.home() / "cu130-slim"))
ENV_FILE = REPO / "deploy" / "socialauto-standalone" / ".env"
PSQL = ["docker", "exec", "social-postgres", "psql", "-U", "social_user",
        "-d", "social_automation", "-tA", "-F", "|"]


def env_flags() -> dict:
    flags = {}
    try:
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line.startswith("COMMENT_AUTOREPLY") and "=" in line:
                k, v = line.split("=", 1)
                flags[k] = v
    except OSError as exc:
        flags["_error"] = str(exc)
    flags.setdefault("COMMENT_AUTOREPLY_ENABLED", "false (unset)")
    flags.setdefault("COMMENT_AUTOREPLY_PLATFORMS", "linkedin,facebook,instagram (default)")
    flags.setdefault("COMMENT_AUTOREPLY_INTERVAL_MIN", "30 (default)")
    return flags


def docker_reachable() -> bool:
    try:
        out = subprocess.run(
            ["docker", "exec", "social-postgres", "true"],
            capture_output=True, timeout=15,
        )
        return out.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def sql(query: str) -> list[list[str]]:
    try:
        out = subprocess.run(
            PSQL + ["-c", query], capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [[f"SQL_ERROR: docker unreachable ({exc})"]]
    if out.returncode != 0:
        return [[f"SQL_ERROR: {out.stderr.strip()[:200]}"]]
    return [r.split("|") for r in out.stdout.strip().splitlines() if r.strip()]


def sweep_stats() -> dict:
    rows = sql(
        "SELECT platform, COALESCE(meta_data->>'outcome','?'), count(*) "
        "FROM analytics_events WHERE event_type='comment_autoreply' "
        "AND created_at > now() - interval '7 days' "
        "GROUP BY 1,2 ORDER BY 1,3 DESC"
    )
    by_platform: dict[str, dict[str, int]] = {}
    for p, outcome, n in rows:
        if p.startswith("SQL_ERROR"):
            return {"error": p}
        by_platform.setdefault(p, {})[outcome] = int(n)
    last = sql(
        "SELECT platform, meta_data->>'outcome', platform_event_id, created_at "
        "FROM analytics_events WHERE event_type='comment_autoreply' "
        "ORDER BY created_at DESC LIMIT 5"
    )
    return {"by_platform_7d": by_platform, "latest": last}


def gated_queue() -> list:
    return sql(
        "SELECT platform, action, status, meta_data->>'reply_to_comment', "
        "created_at FROM engagement_actions "
        "WHERE status='pending_human_gate' "
        "AND meta_data ? 'reply_to_comment' "
        "ORDER BY created_at DESC LIMIT 20"
    )


def hourly_replies() -> int:
    rows = sql(
        "SELECT count(*) FROM analytics_events WHERE event_type='comment_autoreply' "
        "AND meta_data->>'outcome'='replied' "
        "AND created_at > now() - interval '1 hour'"
    )
    try:
        return int(rows[0][0])
    except (IndexError, ValueError):
        return -1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    flags = env_flags()
    if not docker_reachable():
        report_early = {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "env": flags,
            "enabled": str(flags.get("COMMENT_AUTOREPLY_ENABLED", "")).lower() == "true",
            "docker": "UNREACHABLE — DB queries skipped (Docker Desktop vsock flap? see wsl-docker-doctor)",
        }
        if args.json:
            print(json.dumps(report_early, indent=2, default=str))
        else:
            print("=== comment-autoreply status ===")
            print(f"enabled: {report_early['enabled']}")
            print(f"docker: {report_early['docker']}")
        return 0
    stats = sweep_stats()
    gated = gated_queue()
    per_hour = hourly_replies()
    cap = int(flags.get("COMMENT_AUTOREPLY_MAX_PER_HOUR", "10") or 10)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "env": flags,
        "enabled": str(flags.get("COMMENT_AUTOREPLY_ENABLED", "")).lower() == "true",
        "sweep": stats,
        "gated_queue_pending": len([g for g in gated if not str(g[0]).startswith("SQL_ERROR")]),
        "gated_queue_rows": gated[:20],
        "replies_last_hour": per_hour,
        "hourly_cap": cap,
    }

    if args.json:
        print(json.dumps(report, indent=2, default=str))
        return 0

    print("=== comment-autoreply status ===")
    print(f"enabled: {report['enabled']}  platforms: {flags.get('COMMENT_AUTOREPLY_PLATFORMS')}  "
          f"interval: {flags.get('COMMENT_AUTOREPLY_INTERVAL_MIN')}min")
    print(f"replies last hour: {per_hour}/{cap}")
    print("\n-- sweep outcomes (7d) --")
    bp = stats.get("by_platform_7d", {})
    if not bp:
        print("  (no comment_autoreply events yet — lane never fired or disabled)")
    for plat, outcomes in bp.items():
        print(f"  {plat}: " + ", ".join(f"{k}={v}" for k, v in outcomes.items()))
    print("\n-- latest events --")
    for r in stats.get("latest", [])[:5]:
        print("  " + " | ".join(str(x)[:60] for x in r))
    print(f"\n-- gated queue (pending_human_gate w/ reply_to_comment): {report['gated_queue_pending']} --")
    for r in gated[:10]:
        print("  " + " | ".join(str(x)[:60] for x in r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
