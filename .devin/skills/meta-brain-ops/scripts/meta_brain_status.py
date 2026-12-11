#!/usr/bin/env python3
"""meta_brain_status.py — one-glance health for the meta-brain loop.

Verdicts: ARMED (ticking fresh), STALE (last tick too old), BACKOFF (quota),
DEAD (never ran / no log). --json for machines, --alert posts real problems
to TG #ops.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
LOG = os.path.join(HOME, "logs", "meta-brain-tick.log")
STATE = os.path.join(HOME, ".local", "state", "meta-brain")
OUT = os.path.join(STATE, "last-tick-out.txt")
BACKOFF = os.path.join(STATE, "quota-backoff")
TICK_MAX_AGE = 3 * 3600  # cron cadence is 2h; 3h = one missed tick tolerated


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--alert", action="store_true")
    args = ap.parse_args()

    now = time.time()
    rep = {"verdict": "DEAD", "problems": [], "notes": []}

    # cron armed?
    try:
        cron = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10).stdout
        rep["cron_armed"] = "meta_brain_tick.sh" in cron or "meta-brain-tick" in cron
    except Exception:
        rep["cron_armed"] = False
    if not rep["cron_armed"]:
        rep["problems"].append("no crontab entry for meta_brain_tick.sh")

    # quota backoff
    if os.path.exists(BACKOFF):
        age = now - os.path.getmtime(BACKOFF)
        if age < 43200:
            rep["verdict"] = "BACKOFF"
            rep["backoff_remaining_min"] = int((43200 - age) / 60)
        else:
            rep["notes"].append("stale backoff file (expired)")

    # last tick
    last_tick = None
    if os.path.exists(LOG):
        try:
            with open(LOG, errors="replace") as f:
                tail = f.readlines()[-200:]
            for line in reversed(tail):
                m = re.match(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})Z --- tick start", line)
                if m:
                    from datetime import datetime, timezone
                    last_tick = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
                    break
        except Exception as e:
            rep["problems"].append(f"log unreadable: {e}")
    if last_tick:
        rep["last_tick_age_min"] = int((now - last_tick) / 60)
        if rep["verdict"] != "BACKOFF":
            rep["verdict"] = "ARMED" if (now - last_tick) < TICK_MAX_AGE else "STALE"
        if (now - last_tick) >= TICK_MAX_AGE and rep["verdict"] != "BACKOFF":
            rep["problems"].append(f"last tick {rep['last_tick_age_min']}min ago (>3h)")
    elif rep["verdict"] != "BACKOFF":
        rep["problems"].append("no tick start found in log")

    # last outcome
    if os.path.exists(OUT):
        try:
            with open(OUT, errors="replace") as f:
                out = f.read()
            m = re.search(r"^TICK-STATUS: *(\w+)", out, re.M)
            rep["last_status"] = m.group(1) if m else "none"
            m = re.search(r"^TICK-SUMMARY: *(.*)", out, re.M)
            rep["last_summary"] = (m.group(1).strip()[:120]) if m else ""
        except Exception:
            pass

    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        print(f"verdict: {rep['verdict']}")
        print(f"cron armed: {rep['cron_armed']}")
        if "last_tick_age_min" in rep:
            print(f"last tick: {rep['last_tick_age_min']}min ago")
        print(f"last status: {rep.get('last_status', 'n/a')} — {rep.get('last_summary', '')}")
        for p in rep["problems"]:
            print(f"PROBLEM: {p}")
        for n in rep["notes"]:
            print(f"note: {n}")

    if args.alert and rep["problems"] and rep["verdict"] not in ("BACKOFF",):
        subprocess.run(
            ["python3", os.path.join(HOME, "scripts", "tg_alert.py"), "ops",
             "meta-brain " + rep["verdict"] + ": " + "; ".join(rep["problems"])[:300]],
            capture_output=True, timeout=30,
        )
    return 0 if rep["verdict"] in ("ARMED", "BACKOFF") else 1


if __name__ == "__main__":
    sys.exit(main())
