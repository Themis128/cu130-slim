#!/usr/bin/env python3
"""notify_brain_status.py — health verdict for the notification ingest lane.

Verdict: ARMED / STALE / DEAD
  ARMED — cron entry present AND last ingest run fresh (<90 min)
  STALE — cron present but last ingest older than 90 min (or never ran)
  DEAD  — no cron entry found

Usage:
    notify_brain_status.py            # human verdict
    notify_brain_status.py --json     # machine-readable
    notify_brain_status.py --alert    # TG #ops alert when not ARMED
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

STATE = Path.home() / ".local" / "state" / "notify-brain" / "last-ingest.json"
LOG = Path.home() / "logs" / "notify-ingest.log"
FRESH_MIN = 90  # cron is */30 — three missed runs = stale


def cron_armed() -> bool:
    try:
        r = subprocess.run(["crontab", "-l"], capture_output=True, text=True,
                           timeout=15)
        return "notify_ingest" in r.stdout
    except (OSError, subprocess.TimeoutExpired):
        return False


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--alert", action="store_true")
    args = ap.parse_args()

    armed_cron = cron_armed()
    last_ts, age_min, staged = None, None, None
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
        last_ts = data.get("ts")
        staged = data.get("staged") or []
        run_t = datetime.strptime(last_ts, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=UTC).timestamp()
        age_min = (time.time() - run_t) / 60
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        pass

    if not armed_cron:
        verdict, problems = "DEAD", ["no notify_ingest cron entry"]
    elif age_min is None:
        verdict, problems = "STALE", ["never ran (no last-ingest.json)"]
    elif age_min > FRESH_MIN:
        verdict, problems = "STALE", [f"last ingest {int(age_min)}m ago"]
    else:
        verdict, problems = "ARMED", []

    out = {
        "verdict": verdict,
        "cron_armed": armed_cron,
        "last_ingest": last_ts,
        "age_min": round(age_min, 1) if age_min is not None else None,
        "last_staged": staged,
        "problems": problems,
    }
    if args.json:
        print(json.dumps(out, indent=1))
    else:
        print(f"notify-brain ingest: {verdict} "
              f"(cron={'yes' if armed_cron else 'NO'}, "
              f"last={last_ts or 'never'})")
        for p in problems:
            print(f"  - {p}")

    if args.alert and verdict != "ARMED":
        subprocess.run(
            ["python3", str(Path.home() / "scripts" / "tg_alert.py"),
             "ops", f"notify-brain ingest {verdict}: {'; '.join(problems)}"
             " — notification surfaces may be unmonitored"],
            timeout=30, capture_output=True)
    return 0 if verdict == "ARMED" else 1


if __name__ == "__main__":
    sys.exit(main())
