#!/usr/bin/env python3
"""nbreport_status.py — Redis-side truth for notebook report delivery.

The IMAP check (report_delivery_watch.py) proves an email ARRIVED; this
proves the report pipeline RAN. `run_notebook_report` writes Redis dedupe
keys under `nbreport:<state>:<notebook>:<YYYY-MM-DD>`:

  running:<nb>:<day>   task claimed, papermill in flight (or wedged — see SKILL.md)
  done:<nb>:<day>      notebook executed successfully
  sent:<nb>:<day>:<hash>  email dispatched (hash = dedupe token)

Use when a report email is missing: no keys at all = beat/worker never ran
it (check celery-beat crash-loops first — 2026-12-10 incident); running
with no done/sent for >30min = wedged kernel.

Usage:
  nbreport_status.py                 # today (UTC)
  nbreport_status.py --date 2026-12-09
  nbreport_status.py --all           # every nbreport key ever
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ENV_FILE = Path.home() / "cu130-slim" / ".env"


def _env(key: str) -> str:
    try:
        for line in ENV_FILE.read_text().splitlines():
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return os.environ.get(key, "")


def _redis(*args: str) -> str:
    pw = _env("REDIS_PASSWORD")
    cmd = ["docker", "exec", "redis", "redis-cli", "-a", pw, "--no-auth-warning", *args]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    ap.add_argument("--all", action="store_true", help="scan every nbreport key")
    args = ap.parse_args()

    pattern = "nbreport:*" if args.all else f"nbreport:*{args.date}*"
    raw = _redis("--scan", "--pattern", pattern)
    keys = sorted(k for k in raw.split() if k.startswith("nbreport:"))
    if not keys:
        print(f"no nbreport keys for {args.date if not args.all else 'any date'}")
        return 1

    # group: state -> notebook -> detail
    rows: dict[str, dict[str, list[str]]] = {}
    for k in keys:
        parts = k.split(":")
        # nbreport:sent:<nb>:<day>:<hash>  vs  nbreport:<state>:<nb>:<day>
        if parts[1] == "sent":
            state, nb, day = "sent", parts[2], parts[3]
        else:
            state, nb, day = parts[1], parts[2], parts[3]
        rows.setdefault(day, {}).setdefault(nb, {}).setdefault(state, []).append(k)

    for day in sorted(rows):
        print(f"== {day} ==")
        for nb in sorted(rows[day]):
            states = rows[day][nb]
            flags = []
            for st in ("running", "done", "sent"):
                if st in states:
                    extra = f" ({len(states[st])})" if len(states[st]) > 1 else ""
                    flags.append(f"{st}{extra}")
            verdict = "DELIVERED" if "sent" in states else ("EXECUTED" if "done" in states else "IN-FLIGHT/WEDGED")
            print(f"  {nb:28s} {' '.join(flags):28s} {verdict}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
