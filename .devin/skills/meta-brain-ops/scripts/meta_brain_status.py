#!/usr/bin/env python3
"""meta_brain_status.py — one-glance health for the meta-brain loop.

The meta-brain is dual-lane: Windows schtasks is the primary lane and the WSL
cron lane is the backup. Since 2026-12-11 both lanes arbitrate through shared
Windows-hosted state (`cross-lane-claim-<slot>` and `quota-backoff`), visible
from WSL as `/mnt/c/Users/tbaltzakis/.local/state/meta-brain`. Older deployed
wrappers also leave WSL-local logs/output. This report therefore aggregates
both topologies instead of treating the WSL-local lane as the whole brain.

Verdicts: ARMED (a scheduler lane is armed and tick evidence is fresh),
STALE (a lane is armed but evidence is too old), BACKOFF (quota circuit
breaker active), DEAD (no positively armed lane or no usable tick evidence).
--json for machines, --alert posts real problems to TG #ops.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
WIN_USER = os.environ.get("META_BRAIN_WIN_USER", "tbaltzakis")
WIN_HOME = Path(os.environ.get("META_BRAIN_WIN_HOME", f"/mnt/c/Users/{WIN_USER}"))
WIN_STATE = Path(os.environ.get("META_BRAIN_WIN_STATE", str(WIN_HOME / ".local" / "state" / "meta-brain")))
WSL_STATE = Path(os.environ.get("META_BRAIN_WSL_STATE", str(HOME / ".local" / "state" / "meta-brain")))
WSL_LOG = Path(os.environ.get("META_BRAIN_WSL_LOG", str(HOME / "logs" / "meta-brain-tick.log")))
WIN_LOG = Path(os.environ.get("META_BRAIN_WIN_LOG", str(WIN_HOME / "logs" / "meta-brain-tick.log")))
SHARED_LOG = WIN_STATE / "meta-brain-tick.log"
WSL_TICK_SCRIPT = Path(os.environ.get("META_BRAIN_WSL_TICK_SCRIPT", str(HOME / "scripts" / "meta_brain_tick.sh")))
WIN_TICK_SCRIPT = Path(os.environ.get("META_BRAIN_WIN_TICK_SCRIPT", str(WIN_HOME / "scripts" / "meta_brain_tick_win.py")))
TICK_MAX_AGE = 3 * 3600  # cadence is 2h; 3h = one missed tick tolerated
BACKOFF_TTL = 12 * 3600
SLOT_SECONDS = 7200

TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})Z\s+(.*)$")
START_RE = re.compile(r"--- tick start(?: \(([^)]+)\))? ---")
CLAIM_RE = re.compile(r"cross-lane-claim-(\d+)$")


def iso_to_epoch(value):
    try:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1]
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return None


def epoch_iso(epoch):
    if not epoch:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm_lane(value, default=None):
    text = (value or "").lower()
    if "windows" in text:
        return "windows"
    if "wsl" in text:
        return "wsl"
    return default or "unknown"


def read_text(path, limit=None):
    try:
        data = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""
    if limit and len(data) > limit:
        return data[-limit:]
    return data


def scan_tick_log(path, default_lane):
    """Return tick-start events from one log file.

    Canonical post-arbitration logs label starts as `(wsl lane)` or
    `(windows lane)`. Older deployed wrappers used separate unlabeled files;
    for those, the file's home lane supplies the default.
    """
    events = []
    if not path.exists():
        return events
    lines = read_text(path, limit=400000).splitlines()[-1000:]
    for idx, line in enumerate(lines):
        mts = TS_RE.match(line)
        if not mts:
            continue
        start = START_RE.search(mts.group(2))
        if not start:
            continue
        epoch = iso_to_epoch(mts.group(1))
        if epoch is None:
            continue
        # Both wrappers write the start line before the mkdir claim. A start
        # immediately followed by "claim exists ... skip" proves scheduler
        # liveness only; it is not a second brain tick and must not mask a
        # stuck/foreign claim as fresh brain activity.
        skipped = False
        for follow in lines[idx + 1:idx + 8]:
            fmts = TS_RE.match(follow)
            if fmts and START_RE.search(fmts.group(2)):
                break
            if "cross-lane claim exists" in follow and "skip" in follow:
                skipped = True
                break
        events.append({
            "time": epoch,
            "lane": norm_lane(start.group(1), default_lane),
            "path": str(path),
            "kind": "scheduler_skip" if skipped else "tick_start",
        })
    return events


def parse_owner(owner_file):
    text = read_text(owner_file, limit=2000)
    lane = None
    stamp = None
    values = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key.strip().lower()] = value.strip()
    if values.get("lane"):
        lane = norm_lane(values["lane"], None)
    if values.get("time"):
        raw = values["time"]
        try:
            stamp = float(raw)
        except ValueError:
            stamp = iso_to_epoch(raw)
    if lane is None or stamp is None:
        parts = text.split()
        for part in parts:
            if lane is None and part.lower() in ("wsl", "windows"):
                lane = part.lower()
            if stamp is None and re.fullmatch(r"\d{10}(?:\.\d+)?", part):
                stamp = float(part)
    return lane or "unknown", stamp


def scan_claims(state_dirs, now):
    claims = []
    seen = set()
    for state_name, state_dir in state_dirs.items():
        try:
            children = list(state_dir.glob("cross-lane-claim-*"))
        except Exception:
            continue
        for claim in children:
            key = str(claim)
            if key in seen:
                continue
            seen.add(key)
            m = CLAIM_RE.search(claim.name)
            if not m:
                continue
            slot = int(m.group(1))
            lane, owner_stamp = parse_owner(claim / "owner")
            try:
                mtime = claim.stat().st_mtime
            except Exception:
                mtime = None
            observed = owner_stamp or mtime
            claims.append({
                "slot": slot,
                "path": str(claim),
                "state": state_name,
                "owner_lane": lane,
                "time": observed,
                "time_iso": epoch_iso(observed),
                "age_min": int((now - observed) / 60) if observed else None,
                "current_slot": slot == int(now // SLOT_SECONDS),
            })
    claims.sort(key=lambda item: (item.get("time") or 0), reverse=True)
    return claims


def scan_outputs(state_dirs):
    outputs = []
    for state_name, state_dir in state_dirs.items():
        path = state_dir / "last-tick-out.txt"
        if not path.exists():
            continue
        try:
            stat = path.stat()
        except Exception:
            continue
        text = read_text(path, limit=200000)
        status = None
        summary = ""
        m = re.search(r"^TICK-STATUS: *(\w+)", text, re.M)
        if m:
            status = m.group(1)
        m = re.search(r"^TICK-SUMMARY: *(.*)", text, re.M)
        if m:
            summary = m.group(1).strip()[:160]
        outputs.append({
            "state": state_name,
            "path": str(path),
            "mtime": stat.st_mtime,
            "mtime_iso": epoch_iso(stat.st_mtime),
            "size": stat.st_size,
            "status": status or "none",
            "summary": summary,
        })
    outputs.sort(key=lambda item: item["mtime"], reverse=True)
    return outputs


def scan_backoffs(state_dirs, now):
    backoffs = []
    for state_name, state_dir in state_dirs.items():
        path = state_dir / "quota-backoff"
        if not path.exists():
            continue
        try:
            mtime = path.stat().st_mtime
        except Exception:
            continue
        age = now - mtime
        backoffs.append({
            "state": state_name,
            "path": str(path),
            "mtime": mtime,
            "active": age < BACKOFF_TTL,
            "remaining_min": max(0, int((BACKOFF_TTL - age) / 60)),
        })
    backoffs.sort(key=lambda item: item["mtime"], reverse=True)
    return backoffs


def probe_wsl_cron():
    try:
        cp = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
    except Exception as exc:
        return {"state": "unknown", "armed": False, "detail": f"crontab probe failed: {exc}"}
    cron = cp.stdout or ""
    armed = "meta_brain_tick.sh" in cron or "meta-brain-tick" in cron
    if armed:
        return {"state": "armed", "armed": True, "detail": "crontab entry present"}
    if cp.returncode != 0:
        detail = (cp.stderr or cp.stdout or "crontab unavailable").strip().splitlines()
        return {"state": "unarmed", "armed": False, "detail": detail[0] if detail else "crontab unavailable"}
    return {"state": "unarmed", "armed": False, "detail": "no crontab entry for meta_brain_tick.sh"}


def parse_ps_date(value):
    if not isinstance(value, str):
        return None
    m = re.search(r"/Date\((-?\d+)(?:[+-]\d+)?\)/", value)
    if not m:
        return None
    try:
        epoch = int(m.group(1)) / 1000.0
    except Exception:
        return None
    # Scheduler JSON can represent never-ran as a pre-1970 or year-1601 date.
    return epoch if epoch > 946684800 else None


def probe_windows_task():
    """Positive scheduler evidence for the Windows primary lane.

    `powershell.exe` is reachable inside WSL on this host. Absence of the
    executable means the lane is unknown, not proof that Windows is dead.
    """
    exe = "powershell" if os.name == "nt" else "powershell.exe"
    if not shutil.which(exe) and os.name != "nt" and shutil.which("powershell"):
        exe = "powershell"
    if not shutil.which(exe):
        return {"state": "unknown", "armed": False, "detail": f"{exe} not available for scheduler probe"}

    ps = (
        "(Get-ScheduledTask -TaskName MetaBrainTick -ErrorAction Stop | "
        "Select-Object -Property TaskName,State,TaskPath | ConvertTo-Json -Compress); "
        "(Get-ScheduledTaskInfo -TaskName MetaBrainTick | "
        "Select-Object -Property LastRunTime,LastTaskResult,NextRunTime,NumberOfMissedRuns | "
        "ConvertTo-Json -Compress)"
    )
    cp = None
    rows = []
    last_error = ""
    # WSL/Windows interop occasionally emits a transient vsock error or drops
    # the first probe while a tick is active. Retry briefly before degrading the
    # lane to unknown; never mistake that probe failure for a dead scheduler.
    for _attempt in range(3):
        try:
            cp = subprocess.run([exe, "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=10)
        except Exception as exc:
            last_error = f"scheduler probe failed: {exc}"
            continue
        rows = []
        for line in (cp.stdout or "").splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
        if len(rows) >= 2:
            break
        last_error = (cp.stderr or cp.stdout or "scheduler probe returned no JSON").strip().replace("\r", " ")
        time.sleep(0.2)
    if cp is None:
        return {"state": "unknown", "armed": False, "detail": last_error or "scheduler probe failed"}

    if len(rows) < 2:
        err = last_error
        if cp.returncode != 0 or err:
            # A missing task is negative evidence; a probe failure is not.
            if re.search(r"cannot find|no task|not found|No MSFT_ScheduledTask", err, re.I):
                return {"state": "unarmed", "armed": False, "detail": "MetaBrainTick scheduled task not found"}
            return {"state": "unknown", "armed": False, "detail": (err or "scheduler probe returned no JSON")[:180]}
        return {"state": "unarmed", "armed": False, "detail": "MetaBrainTick scheduled task not found"}

    task, info = rows[0], rows[1]
    state = task.get("State")
    state_name = str(state)
    armed_states = {2, 3, 4, "2", "3", "4", "Queued", "Ready", "Running"}
    armed = state in armed_states
    if isinstance(state, int):
        state_name = {1: "Disabled", 2: "Queued", 3: "Ready", 4: "Running"}.get(state, str(state))
    last_run = parse_ps_date(info.get("LastRunTime"))
    next_run = parse_ps_date(info.get("NextRunTime"))
    return {
        "state": "armed" if armed else "unarmed",
        "armed": armed,
        "detail": f"MetaBrainTick state={state_name}",
        "task_state": state_name,
        "last_run_epoch": last_run,
        "last_run_iso": epoch_iso(last_run),
        "last_task_result": info.get("LastTaskResult"),
        "next_run_epoch": next_run,
        "next_run_iso": epoch_iso(next_run),
        "missed_runs": info.get("NumberOfMissedRuns"),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--alert", action="store_true")
    args = ap.parse_args()

    now = time.time()
    state_dirs = {"windows_shared": WIN_STATE, "wsl_local": WSL_STATE}
    rep = {
        "verdict": "DEAD",
        "problems": [],
        "warnings": [],
        "notes": [],
        "topology": {
            "windows_primary_state": str(WIN_STATE),
            "wsl_backup_state": str(WSL_STATE),
            "windows_shared_state_reachable": WIN_STATE.exists(),
            "windows_home_reachable": WIN_HOME.exists(),
        },
        "lanes": {
            "windows": {
                "role": "primary",
                "script_path": str(WIN_TICK_SCRIPT),
                "script_present": WIN_TICK_SCRIPT.exists(),
                "last_tick_epoch": None,
                "last_tick_iso": None,
                "last_tick_age_min": None,
            },
            "wsl": {
                "role": "backup",
                "script_path": str(WSL_TICK_SCRIPT),
                "script_present": WSL_TICK_SCRIPT.exists(),
                "last_tick_epoch": None,
                "last_tick_iso": None,
                "last_tick_age_min": None,
            },
        },
    }

    # Scheduler facts: one missing backup lane is degraded redundancy, not a
    # dead brain while the other lane is positively armed.
    wsl_cron = probe_wsl_cron()
    win_task = probe_windows_task()
    rep["cron_armed"] = bool(wsl_cron.get("armed"))
    rep["windows_task_armed"] = bool(win_task.get("armed"))
    rep["lanes"]["wsl"]["scheduler"] = wsl_cron
    rep["lanes"]["windows"]["scheduler"] = win_task
    any_scheduler_armed = bool(wsl_cron.get("armed") or win_task.get("armed"))
    rep["any_scheduler_armed"] = any_scheduler_armed

    # Tick starts can live in the new shared log and in either legacy lane log.
    events = []
    log_specs = [
        (SHARED_LOG, None, "shared"),
        (WSL_LOG, "wsl", "wsl-legacy"),
        (WIN_LOG, "windows", "windows-legacy"),
    ]
    seen_logs = set()
    existing_logs = []
    for path, default_lane, label in log_specs:
        key = str(path)
        if key in seen_logs:
            continue
        seen_logs.add(key)
        if not path.exists():
            continue
        existing_logs.append(str(path))
        for event in scan_tick_log(path, default_lane):
            event["log_source"] = label
            events.append(event)
    rep["log_paths"] = existing_logs

    lane_ticks = {}
    evidence = []
    for event in events:
        lane = event["lane"]
        evidence.append((event["time"], f"tick start in {event['log_source']} log"))
        if lane in rep["lanes"]:
            lane_ticks[lane] = max(lane_ticks.get(lane, 0), event["time"])

    # Scheduler LastRunTime is weaker than wrapper evidence, but it is useful
    # when a topology migration left the log in an unexpected place.
    win_last_run = win_task.get("last_run_epoch")
    if win_last_run:
        evidence.append((win_last_run, "Windows MetaBrainTick LastRunTime"))
        lane_ticks["windows"] = max(lane_ticks.get("windows", 0), win_last_run)

    claims = scan_claims(state_dirs, now)
    rep["claims"] = claims[:8]
    current_claims = [claim for claim in claims if claim.get("current_slot")]
    if current_claims:
        rep["current_claim"] = current_claims[0]
    for claim in claims:
        if claim.get("time"):
            evidence.append((claim["time"], f"cross-lane claim slot {claim['slot']} owner {claim.get('owner_lane')}"))
            lane = claim.get("owner_lane")
            if lane in rep["lanes"]:
                lane_ticks[lane] = max(lane_ticks.get(lane, 0), claim["time"])

    outputs = scan_outputs(state_dirs)
    rep["outputs"] = outputs
    if outputs:
        newest = outputs[0]
        rep["last_status"] = newest["status"]
        rep["last_summary"] = newest["summary"]
        rep["last_output_path"] = newest["path"]
        rep["last_output_state"] = newest["state"]
        # Output mtimes are weak fallback evidence only; prefer explicit tick
        # starts, scheduler LastRunTime, and cross-lane claims when available.
        if not evidence:
            evidence.append((newest["mtime"], f"output artifact {newest['state']}"))

    backoffs = scan_backoffs(state_dirs, now)
    rep["backoffs"] = backoffs
    active_backoff = next((item for item in backoffs if item["active"]), None)

    for lane, epoch in lane_ticks.items():
        if epoch and lane in rep["lanes"]:
            rep["lanes"][lane]["last_tick_epoch"] = epoch
            rep["lanes"][lane]["last_tick_iso"] = epoch_iso(epoch)
            rep["lanes"][lane]["last_tick_age_min"] = int((now - epoch) / 60)

    if not WIN_STATE.exists():
        rep["warnings"].append(f"Windows shared state not visible at {WIN_STATE}; using WSL-local evidence only")
    for lane in ("windows", "wsl"):
        lane_rep = rep["lanes"][lane]
        sched = lane_rep.get("scheduler", {})
        if not sched.get("armed"):
            rep["warnings"].append(
                f"{lane} {lane_rep['role']} lane not positively armed ({sched.get('state', 'unknown')}: {sched.get('detail', 'no detail')})"
            )
        if sched.get("armed") and not lane_rep.get("script_present"):
            rep["warnings"].append(f"{lane} scheduler is armed but script is missing: {lane_rep['script_path']}")

    if evidence:
        last_evidence, source = max(evidence, key=lambda item: item[0])
        age = now - last_evidence
        rep["last_tick_age_min"] = int(age / 60)
        rep["last_tick_time"] = epoch_iso(last_evidence)
        rep["last_tick_source"] = source
        fresh = age < TICK_MAX_AGE
        any_evidence = True
    else:
        fresh = False
        any_evidence = False

    if active_backoff:
        rep["verdict"] = "BACKOFF"
        rep["backoff_remaining_min"] = active_backoff["remaining_min"]
        rep["backoff_path"] = active_backoff["path"]
    elif fresh and any_scheduler_armed:
        rep["verdict"] = "ARMED"
    elif any_evidence and any_scheduler_armed:
        rep["verdict"] = "STALE"
        rep["problems"].append(f" freshest cross-lane tick evidence is {rep['last_tick_age_min']}min old (>3h)".strip())
    else:
        rep["verdict"] = "DEAD"
        if not any_scheduler_armed:
            rep["problems"].append("no meta-brain scheduler lane is positively armed (Windows task or WSL cron)")
        if not any_evidence:
            rep["problems"].append("no tick start, cross-lane claim, scheduler run, or output artifact found in either lane topology")

    if rep["verdict"] == "ARMED":
        # Redundancy loss is important context but must not flip the estate to
        # DEAD while the sibling lane is armed and fresh.
        if rep["warnings"]:
            rep["notes"].append("overall verdict is healthy; warnings describe lane-redundancy degradation")
    if len(existing_logs) > 1:
        rep["notes"].append("legacy and shared log topologies were aggregated")

    if args.json:
        print(json.dumps(rep, indent=2, sort_keys=True))
    else:
        print(f"verdict: {rep['verdict']}")
        print(f"windows primary armed: {rep['windows_task_armed']} ({win_task.get('detail', 'n/a')})")
        print(f"wsl backup armed: {rep['cron_armed']} ({wsl_cron.get('detail', 'n/a')})")
        if "last_tick_age_min" in rep:
            print(f"last tick evidence: {rep['last_tick_age_min']}min ago via {rep.get('last_tick_source', 'unknown')}")
        if rep.get("current_claim"):
            claim = rep["current_claim"]
            print(f"current slot claim: slot {claim['slot']} owner {claim.get('owner_lane', 'unknown')}")
        print(f"last status: {rep.get('last_status', 'n/a')} — {rep.get('last_summary', '')}")
        for problem in rep["problems"]:
            print(f"PROBLEM: {problem}")
        for warning in rep["warnings"]:
            print(f"WARNING: {warning}")
        for note in rep["notes"]:
            print(f"note: {note}")

    if args.alert and rep["problems"] and rep["verdict"] not in ("BACKOFF",):
        subprocess.run(
            [
                "python3",
                str(HOME / "scripts" / "tg_alert.py"),
                "ops",
                "meta-brain " + rep["verdict"] + ": " + "; ".join(rep["problems"])[:300],
            ],
            capture_output=True,
            timeout=30,
        )
    return 0 if rep["verdict"] in ("ARMED", "BACKOFF") else 1


if __name__ == "__main__":
    sys.exit(main())
