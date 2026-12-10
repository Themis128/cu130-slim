#!/usr/bin/env python3
"""Compose-project topology audit — catches runtime services running under
the WRONG compose project (the 2026-12-10 dev-celery-beat duplicate-scheduler
incident: `docker compose up celery-beat` from the repo root spawned a second
beat dispatching all ~145 schedules).

Topology (AGENTS.md):
  - `socialauto-standalone` (deploy/socialauto-standalone/) = LIVE runtime.
  - repo-root `cu130-slim` project = infra + a profiles:["dev"] dev stack
    (dev-postgres, dev-n8n, dev-celery-beat, ...). Dev duplicates of passive
    infra are intentional; duplicates of DISPATCHERS/EXECUTORS are not —
    a second celery-beat/workers/n8n double-fires every scheduled task.

Rules:
  FAIL — a critical runtime service (celery-beat, social-api, social-worker-*,
         n8n, n8n-task-runner) runs under any project != socialauto-standalone,
         or the same critical service runs in 2+ projects.
  WARN — any other runtime service running outside socialauto-standalone
         (usually an intentional dev-profile duplicate).

Runtime service list is read live from
deploy/socialauto-standalone/docker-compose.yml. Exit 1 on FAIL.
"""
import subprocess
import sys
import time
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None

REPO = Path(__file__).resolve().parents[4]
STANDALONE = REPO / "deploy" / "socialauto-standalone" / "docker-compose.yml"
RUNTIME_PROJECT = "socialauto-standalone"

CRITICAL_EXACT = {"celery-beat", "social-api", "n8n", "n8n-task-runner"}
CRITICAL_PREFIXES = ("social-worker",)


def is_critical(service):
    return service in CRITICAL_EXACT or service.startswith(CRITICAL_PREFIXES)


def runtime_services():
    if yaml is not None:
        data = yaml.safe_load(STANDALONE.read_text())
        return set((data or {}).get("services", {}).keys())
    names, in_services = set(), False
    for line in STANDALONE.read_text().splitlines():
        if line.startswith("services:"):
            in_services = True
            continue
        if in_services:
            if line and not line.startswith(" "):
                break
            s = line.strip()
            if s.endswith(":") and not s.startswith("-"):
                names.add(s[:-1])
    return names


def containers():
    fmt = "{{.Names}}|{{.Label \"com.docker.compose.project\"}}|{{.Label \"com.docker.compose.service\"}}|{{.Status}}"
    p = subprocess.run(["docker", "ps", "-a", "--format", fmt],
                       capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        print(f"error: docker ps failed: {p.stderr[:200]}", file=sys.stderr)
        sys.exit(2)
    out = []
    for line in p.stdout.splitlines():
        parts = line.split("|")
        if len(parts) == 4:
            out.append(parts)
    return out


ALERT_STATE = Path("/tmp/compose-topology-audit.lastalert")
ALERT_DEDUPE_S = 20 * 3600
TG_ALERT = REPO / ".devin" / "skills" / "telegram-alert-ops" / "scripts" / "tg_alert.py"


def maybe_alert(failures):
    """TG #ops alert on FAIL, deduped 20h. Best-effort, never raises."""
    try:
        if ALERT_STATE.exists() and time.time() - ALERT_STATE.stat().st_mtime < ALERT_DEDUPE_S:
            return
        if not TG_ALERT.exists():
            return
        text = ("compose-topology-audit FAIL: " + str(len(failures)) +
                " wrong-project/duplicate runtime service(s). " +
                failures[0][:200])
        subprocess.run([sys.executable, str(TG_ALERT), "ops", text],
                       timeout=30, capture_output=True)
        ALERT_STATE.touch()
    except Exception:
        pass


def main():
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--alert", action="store_true",
                    help="send TG #ops alert on FAIL (deduped 20h)")
    args = ap.parse_args()

    runtime = runtime_services()
    print(f"runtime services (from docker-compose.yml): {len(runtime)}")
    failures, warns = [], []
    by_service = {}

    for name, project, service, state in containers():
        if not project or not service:
            continue  # not compose-managed
        by_service.setdefault(service, []).append((name, project, state))

    for service, instances in sorted(by_service.items()):
        if service not in runtime:
            continue
        projects = {p for _, p, _ in instances}
        critical = is_critical(service)
        sev = failures if critical else warns
        tag = "CRITICAL" if critical else "runtime"
        for cname, project, state in instances:
            if project != RUNTIME_PROJECT:
                sev.append(
                    f"{cname}: {tag} service '{service}' runs under project "
                    f"'{project}' (expected '{RUNTIME_PROJECT}') — state={state}")
        if len(projects) > 1:
            sev.append(
                f"'{service}' runs in MULTIPLE projects: "
                + ", ".join(f"{n}({p})" for n, p, _ in instances)
                + (" — DUPLICATE DISPATCH" if critical else " — possible dev-profile duplicate"))

    print()
    for w in warns:
        print(f"WARN: {w}")
    for f in failures:
        print(f"FAIL: {f}")
    if failures:
        if args.alert:
            maybe_alert(failures)
        print(f"\nRESULT: FAIL ({len(failures)} failures, {len(warns)} warnings)")
        print("Fix: runtime compose commands MUST run from "
              "deploy/socialauto-standalone/ — see AGENTS.md topology section.")
        return 1
    print(f"\nRESULT: PASS ({len(warns)} warnings)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
