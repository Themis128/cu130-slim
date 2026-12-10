#!/usr/bin/env python3
"""Guarded celerybeat shelve reset — fixes gdbm permission errors and
pickle-corrupted schedule entries that crash-loop celery-beat.

Refuses to run unless beat is unhealthy/crash-looping or the shelve fails
to load (--force overrides). Sequence: stop beat -> delete shelve files +
chown 1001:1001 via a root helper container on the backend image ->
start beat -> wait healthy -> verify dispatch + shelve reload.

Safe by design: ScheduleEntry.last_run_at defaults to now, so cleared
entries re-arm at their next slot — no catch-up burst of missed tasks.
"""
import argparse
import subprocess
import sys
import time

CONTAINER = "celery-beat"
VOLUME = "socialauto-standalone_celerybeat-state"
SHELVE_DIR = "/var/lib/celerybeat"
IMAGE = "ghcr.io/themis128/cu130-slim:social-backend-latest"
CRASH_PATTERNS = ("CRITICAL", "TypeError", "Permission denied", "_gdbm.error")


def run(cmd, timeout=60, check=True):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:3])}... rc={p.returncode}: {p.stderr[-300:]}")
    return p


def beat_unhealthy():
    """True if beat is down, restarting, or logging crash signatures."""
    p = run(["docker", "inspect", CONTAINER, "--format", "{{.State.Status}}|{{.RestartCount}}"],
            check=False)
    if p.returncode != 0:
        return True
    status, restarts = p.stdout.strip().split("|")
    if status != "running" or int(restarts) > 5:
        return True
    logs = run(["docker", "logs", CONTAINER, "--since", "15m", "--tail", "3000"],
               timeout=30, check=False)
    text = (logs.stdout or "") + (logs.stderr or "")
    return any(sig in text for sig in CRASH_PATTERNS)


def shelve_loadable():
    # copy-first: beat holds an exclusive gdbm lock on the live file
    p = run(["docker", "exec", CONTAINER, "python", "-c",
             "import shelve,shutil,glob,os;"
             f"src=glob.glob('{SHELVE_DIR}/celerybeat-schedule*');"
             "shutil.copy(src[0],'/tmp/sched-test');"
             "s=shelve.open('/tmp/sched-test',flag='r');"
             "sum(1 for _ in s.values());"
             "os.remove('/tmp/sched-test')"],
            timeout=60, check=False)
    return p.returncode == 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--yes", action="store_true", help="confirm the shelve reset")
    ap.add_argument("--force", action="store_true", help="skip the unhealthy precondition")
    args = ap.parse_args()

    if not args.yes:
        print("dry-run: pass --yes to actually reset the shelve")
        unhealthy = beat_unhealthy()
        loadable = shelve_loadable() if unhealthy else None
        print(f"beat_unhealthy={unhealthy} shelve_loadable={loadable}")
        print("precondition would", "PASS" if (unhealthy or args.force) else "FAIL (use --force)")
        return 0

    if not args.force and not beat_unhealthy():
        print("REFUSING: celery-beat looks healthy. Use --force to override.")
        return 2
    if not args.force and shelve_loadable():
        print("REFUSING: shelve loads fine and beat is not crash-looping. Use --force.")
        return 2

    print("[1/5] stopping celery-beat")
    run(["docker", "stop", CONTAINER], timeout=60)

    print("[2/5] deleting shelve + chown 1001:1001 via helper container")
    helper = (
        "import glob,os;"
        f"files=glob.glob('{SHELVE_DIR}/celerybeat-schedule*');"
        "[os.remove(f) for f in files];"
        f"os.chown('{SHELVE_DIR}',1001,1001);"
        "print('removed',len(files),'files')"
    )
    run(["docker", "run", "--rm", "-v", f"{VOLUME}:{SHELVE_DIR}",
         "--user", "root", "--entrypoint", "python", IMAGE, "-c", helper],
        timeout=120)

    print("[3/5] starting celery-beat")
    run(["docker", "start", CONTAINER], timeout=60)

    print("[4/5] waiting for healthy/logging")
    deadline = time.time() + 120
    ok = False
    while time.time() < deadline:
        p = run(["docker", "inspect", CONTAINER, "--format",
                 "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}"],
                check=False)
        if p.returncode == 0:
            status, health = p.stdout.strip().split("|")
            if status == "running" and health in ("healthy", "none"):
                logs = run(["docker", "logs", CONTAINER, "--since", "2m"],
                           timeout=30, check=False)
                text = (logs.stdout or "") + (logs.stderr or "")
                if not any(sig in text for sig in CRASH_PATTERNS):
                    ok = True
                    break
        time.sleep(5)
    print(f"    {'dispatch loop clean' if ok else 'STILL CRASHING — check docker logs celery-beat'}")

    print("[5/5] verifying shelve recreated + entries dispatch")
    time.sleep(10)
    ls = run(["docker", "exec", CONTAINER, "ls", "-la", SHELVE_DIR], check=False)
    print((ls.stdout or "").strip() or "(shelve not yet recreated — normal until first sync)")
    logs = run(["docker", "logs", CONTAINER, "--since", "3m", "--tail", "200"], check=False)
    due = [l for l in ((logs.stdout or "") + (logs.stderr or "")).splitlines()
           if "Sending due task" in l]
    print(f"    due-task dispatches seen: {len(due)}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
