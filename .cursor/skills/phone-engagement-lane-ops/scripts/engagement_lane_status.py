#!/usr/bin/env python3
"""engagement_lane_status.py — one-shot answer to "is the engagement
equation counting?"

For every phone/PWA engagement lane, reports:
  - acts recorded in engagement_actions over the last N days (per action)
  - cron registration + rotating-dispatcher registration
  - last pass result from the lane log

Exit 0 always — this is a read-only report.

Usage:
  python3 engagement_lane_status.py [--days 7]
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

LANES = {
    # lane tag (meta_data->>'lane') -> (platform, wrapper log, cron lane name)
    "threads-pwa-engage": ("threads", "threads-pwa-engage.log", "threads-engage-pass"),
    "threads-engage-pass": ("threads", "threads-engage.log", "threads-engage-pass"),
    "tiktok-pwa-engage": ("tiktok", "tiktok-pwa-engage.log", "tiktok-pwa-engage"),
    "tiktok-engage-pass": ("tiktok", "tiktok-engage.log", "tiktok-engage-pass"),
    "ig-engage-pass": ("instagram", "ig-engage.log", "ig-engage-pass"),
    "fb-engage-pass": ("facebook", "fb-engage.log", "fb-engage-pass"),
}


def psql(sql: str) -> str:
    r = subprocess.run(
        ["docker", "exec", "-i", "social-postgres", "sh", "-c",
         "psql -U $POSTGRES_USER -d $POSTGRES_DB -At"],
        input=sql.encode(), capture_output=True, timeout=30,
    )
    return r.stdout.decode() if r.returncode == 0 else ""


def acts_per_lane(days: int) -> dict:
    out = psql(
        "select meta_data->>'lane', action, count(*) from engagement_actions "
        f"where meta_data->>'source' = 'phone-pwa-lane' and created_at > now() - interval '{days} days' "
        "group by 1, 2;"
    )
    res = {}
    for line in out.strip().splitlines():
        parts = line.split("|")
        if len(parts) == 3:
            lane, action, count = parts
            res.setdefault(lane, {})[action] = int(count)
    return res


def engine_acts(platform: str, days: int) -> int:
    out = psql(
        "select count(*) from engagement_actions where platform = "
        f"'{platform}' and status = 'acted' and created_at > now() - interval '{days} days' "
        "and (meta_data->>'source' is null or meta_data->>'source' != 'phone-pwa-lane');"
    )
    try:
        return int(out.strip() or 0)
    except ValueError:
        return 0


def cron_lanes() -> str:
    r = subprocess.run(["crontab", "-l"], capture_output=True, timeout=10)
    return r.stdout.decode() if r.returncode == 0 else ""


def dispatcher_lanes() -> str:
    p = Path.home() / "scripts/engagement_daily_vary.py"
    return p.read_text() if p.exists() else ""


def last_pass(logfile: str) -> str:
    log = Path.home() / "logs" / logfile
    if not log.exists():
        return "no log"
    try:
        lines = log.read_text(errors="replace").splitlines()
    except Exception:
        return "unreadable log"
    for line in reversed(lines[-400:]):
        m = re.search(r"pass end rc=(\d+)", line)
        if m:
            ts = line.split()[0] if line else "?"
            return f"{ts} rc={m.group(1)}"
    return "no completed pass in log tail"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    acts = acts_per_lane(args.days)
    crons = cron_lanes()
    disp = dispatcher_lanes()
    report = {}

    for lane, (platform, logfile, cron_name) in LANES.items():
        lane_acts = acts.get(lane, {})
        report[lane] = {
            "platform": platform,
            "recorded_acts": lane_acts,
            "recorded_total": sum(lane_acts.values()),
            "engine_acted_total": engine_acts(platform, args.days),
            "cron_registered": cron_name in crons and not any(
                l.strip().startswith("#") and cron_name in l for l in crons.splitlines() if cron_name in l
            ),
            "dispatcher_registered": f'"{lane}"' in disp or f'"{cron_name}"' in disp,
            "last_pass": last_pass(logfile),
        }

    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"engagement lane status — last {args.days}d\n")
    print(f"{'lane':<22} {'acts':>5} {'engine':>6} {'cron':>4} {'disp':>4}  last pass")
    for lane, r in report.items():
        acts_s = str(r["recorded_total"])
        detail = " ".join(f"{a}:{c}" for a, c in sorted(r["recorded_acts"].items()))
        print(
            f"{lane:<22} {acts_s:>5} {r['engine_acted_total']:>6} "
            f"{'yes' if r['cron_registered'] else 'NO':>4} "
            f"{'yes' if r['dispatcher_registered'] else 'NO':>4}  "
            f"{r['last_pass']}  {detail}"
        )
    blind = [l for l, r in report.items() if r["recorded_total"] == 0 and r["engine_acted_total"] == 0]
    if blind:
        print(f"\nWARNING zero-visibility lanes: {', '.join(blind)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
