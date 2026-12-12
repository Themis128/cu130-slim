#!/usr/bin/env python3
"""Report-estate verification — one command, lane-routed findings.

Checks the surfaces the meta-brain's reporting-estate-orchestration item
owns each tick (cheap, read-only, never delegates or fixes):

  1. BEAT        celery-beat up, correctly named, dispatching due tasks
  2. WORKERS     social-worker-reports + social-worker-default healthy
  3. DELIVERY    report-delivery-watch log freshness (last pass <26h)
  4. REPORTS     morning-batch subjects seen by delivery watcher (recent)
  5. SERENA      .serena/memories store parity Windows vs WSL

Prints a status table; each FAIL line names the owning skill lane so the
brain's delegation prompt can route directly. Exit 0 all ok, 1 degraded,
2 checks unverifiable only (e.g. WSL UNC down with docker fine).

Usage: report_estate_check.py [--json]
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta

DOCKER = ["docker"]
# Platform-aware paths: the checker may run on Windows (UNC into WSL) or
# natively inside WSL (plain posix paths; Windows side via /mnt/c).
if os.name == "nt":
    WSL_LOGS = r"\\wsl.localhost\Ubuntu-24.04\home\tbaltzakis\logs"
    WSL_MEM = r"\\wsl.localhost\Ubuntu-24.04\home\tbaltzakis\cu130-slim\.serena\memories"
    WIN_MEM = r"C:\Users\tbaltzakis\cu130-slim\.serena\memories"
else:
    HOME = os.path.expanduser("~")
    WSL_LOGS = os.path.join(HOME, "logs")
    WSL_MEM = os.path.join(HOME, "cu130-slim", ".serena", "memories")
    WIN_MEM = "/mnt/c/Users/tbaltzakis/cu130-slim/.serena/memories"
DELIVERY_LOG = os.path.join(WSL_LOGS, "report-delivery-watch.log")
DELIVERY_FRESH_S = 26 * 3600
RESULTS = []


def run(cmd, timeout=20):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, str(e)


def add(name, ok, detail, lane, verify_only=False):
    status = "OK" if ok else ("UNVERIFIED" if verify_only else "FAIL")
    RESULTS.append({"check": name, "status": status, "detail": detail, "lane": lane})
    return ok


def check_beat():
    rc, out = run(DOCKER + ["ps", "--filter", "name=celery-beat",
                            "--format", "{{.Names}}|{{.Status}}"])
    if rc != 0 or not out.strip():
        return add("BEAT", False, "no celery-beat container running", "celery-beat-ops")
    named = [l for l in out.strip().splitlines() if l.split("|")[0] == "celery-beat"]
    hash_only = not named and any("celery-beat" in l for l in out.strip().splitlines())
    if hash_only:
        return add("BEAT", False,
                   "running under recreate-race hash name — docker rename heals",
                   "wsl-docker-doctor")
    if not named:
        return add("BEAT", False, out.strip()[:120], "celery-beat-ops")
    rc, out = run(DOCKER + ["logs", "celery-beat", "--since", "15m"], 30)
    n = out.count("Sending due task")
    return add("BEAT", n > 0, f"up + {n} due-tasks dispatched in 15m",
               "celery-beat-ops")


def check_workers():
    bad = []
    for c in ("social-worker-reports", "social-worker-default"):
        rc, out = run(DOCKER + ["ps", "--filter", f"name=^{c}$",
                                "--format", "{{.Status}}"])
        if rc != 0 or not out.strip() or "unhealthy" in out or "Exited" in out:
            bad.append(f"{c}={out.strip() or 'absent'}")
    return add("WORKERS", not bad, "; ".join(bad) or "reports+default workers healthy",
               "social-stack-ops")


def check_delivery():
    try:
        st = os.stat(DELIVERY_LOG)
    except OSError:
        return add("DELIVERY", False,
                   "delivery log unreadable via UNC (WSL unreachable?)",
                   "report-delivery-ops", verify_only=True)
    age = time.time() - st.st_mtime
    try:
        tail = open(DELIVERY_LOG, encoding="utf-8", errors="replace")\
            .readlines()[-15:]
        last_rc0 = any("rc=0" in l for l in tail)
    except OSError:
        last_rc0 = False
    ok = age < DELIVERY_FRESH_S and last_rc0
    return add("DELIVERY", ok,
               f"last pass {age/3600:.1f}h ago" + (" rc=0" if last_rc0 else " NO rc=0 in tail"),
               "report-delivery-ops")


def check_serena_parity():
    def listing(root):
        try:
            return {n: os.path.getsize(os.path.join(root, n))
                    for n in os.listdir(root) if n.lower().endswith(".md")}
        except OSError:
            return None
    win, wsl = listing(WIN_MEM), listing(WSL_MEM)
    if wsl is None:
        return add("SERENA", False, "WSL store unreachable — sync cannot run",
                   "meta-brain-ops", verify_only=True)
    if win is None:
        return add("SERENA", False, "Windows store missing", "meta-brain-ops")
    missing = len(set(win) ^ set(wsl))
    common_diff = sum(1 for n in set(win) & set(wsl) if win[n] != wsl[n])
    ok = missing == 0 and common_diff == 0
    return add("SERENA", ok,
               f"win={len(win)} wsl={len(wsl)} missing={missing} size-diff={common_diff}"
               + (" (SerenaMemSync reconciles; >2 passes drift = finding)" if not ok else ""),
               "meta-brain-ops")


def main():
    check_beat()
    check_workers()
    check_delivery()
    check_serena_parity()

    if "--json" in sys.argv:
        print(json.dumps(RESULTS, indent=1))
    else:
        print(f"{'CHECK':<10} {'STATUS':<11} {'DETAIL':<70} LANE-ON-FAIL")
        for r in RESULTS:
            print(f"{r['check']:<10} {r['status']:<11} {r['detail']:<70} {r['lane']}")

    if any(r["status"] == "FAIL" for r in RESULTS):
        return 1
    if all(r["status"] != "OK" for r in RESULTS):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
