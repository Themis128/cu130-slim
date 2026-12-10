#!/usr/bin/env python3
"""Read-only celery-beat health diagnostic. Exit 1 on FAIL, 0 on PASS/WARN.

Checks: container state, crash signatures in recent logs, due-task dispatch,
__reduce__ presence on custom schedule classes in the RUNNING container,
celerybeat shelve file ownership + real unpickle test, image deploy lag.
"""
import json
import subprocess
import sys

CONTAINER = "celery-beat"
VOLUME = "socialauto-standalone_celerybeat-state"
SHELVE_DIR = "/var/lib/celerybeat"
IMAGE = "ghcr.io/themis128/cu130-slim:social-backend-latest"
CRASH_PATTERNS = ("CRITICAL", "TypeError", "Permission denied", "_gdbm.error")

failures = []
warns = []


def run(cmd, timeout=30, check=False):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if check and p.returncode != 0:
            raise RuntimeError(f"{cmd[:3]}... rc={p.returncode}: {p.stderr[:200]}")
        return p
    except subprocess.TimeoutExpired:
        return None


def dexec(cmd, timeout=60):
    return run(["docker", "exec", CONTAINER] + cmd, timeout=timeout)


def check_container():
    p = run(["docker", "inspect", CONTAINER, "--format",
             "{{.State.Status}}|{{.RestartCount}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.State.StartedAt}}"])
    if p is None or p.returncode != 0:
        failures.append(f"container {CONTAINER}: inspect failed (not running?)")
        return None
    status, restarts, health, started = p.stdout.strip().split("|")
    print(f"[1] container: status={status} health={health} restarts={restarts} started={started}")
    if status != "running":
        failures.append(f"container status={status}")
    elif health == "unhealthy":
        failures.append("container health=unhealthy")
    if int(restarts) > 10:
        warns.append(f"high restart count: {restarts}")
    return status == "running"


def check_logs():
    p = run(["docker", "logs", CONTAINER, "--since", "10m", "--tail", "4000"], timeout=30)
    if p is None:
        failures.append("could not read container logs")
        return
    lines = p.stdout.splitlines() + p.stderr.splitlines()
    hits = [l for l in lines if any(sig in l for sig in CRASH_PATTERNS)]
    due = [l for l in lines if "Scheduler: Sending due task" in l]
    print(f"[2] logs(10m): crash-signature lines={len(hits)} last-due-task={due[-1][:19] if due else 'NONE'}")
    if hits:
        for l in hits[-3:]:
            print(f"    ! {l[:160]}")
        failures.append(f"{len(hits)} crash-signature lines in last 10m")
    if not due:
        failures.append("no 'Sending due task' in last 10m — scheduler not dispatching")


def check_reduce():
    code = (
        "import inspect,app.worker.schedules as s,celery.schedules as cs;"
        "bad=[c.__name__ for c in vars(s).values()"
        " if isinstance(c,type) and issubclass(c,cs.BaseSchedule)"
        " and c is not cs.BaseSchedule and '__reduce__' not in getattr(c,'__dict__',{})"
        " and getattr(c,'__reduce__',None) is getattr(cs.schedule,'__reduce__',None)];"
        "print(bad)"
    )
    p = dexec(["python", "-c", code])
    if p is None or p.returncode != 0:
        warns.append(f"__reduce__ probe failed: {(p.stderr or '')[:120] if p else 'timeout'}")
        return
    bad = p.stdout.strip()
    print(f"[3] custom schedule classes missing own __reduce__: {bad}")
    if bad not in ("[]", ""):
        failures.append(f"schedule classes without __reduce__: {bad}")


def check_shelve():
    p = dexec(["ls", "-la", SHELVE_DIR])
    if p is None or p.returncode != 0:
        failures.append(f"cannot list {SHELVE_DIR} in container")
        return
    files = [l for l in p.stdout.splitlines() if "celerybeat-schedule" in l]
    print(f"[4] shelve dir: {len(files)} schedule file(s)")
    for f in files[:3]:
        print(f"    {f.strip()}")
    if not files:
        warns.append("no shelve file yet (fresh state — entries re-arm on next sync)")
        return
    owner_ok = any(l.split()[2] == "app" or l.split()[2] == "1001" for l in files)
    if not owner_ok:
        failures.append("shelve file not owned by uid 1001 app — gdbm permission crash risk")
    # real unpickle test on a COPY — beat holds an exclusive gdbm lock on the
    # live file (Errno 11 EAGAIN), so probe a /tmp copy instead. Validates the
    # exact pickle-load path that crash-loops beat without touching the lock.
    test = (
        "import shelve,shutil,glob,os;"
        "src=sorted(glob.glob('" + SHELVE_DIR + "/celerybeat-schedule*'));"
        "src=[f for f in src if not f.endswith(('.bak','.dat','.dir','.pag'))] or src;"
        "shutil.copy(src[0],'/tmp/sched-test');"
        "s=shelve.open('/tmp/sched-test',flag='r');"
        "print('entries', sum(1 for _ in s.values()));"
        "os.remove('/tmp/sched-test')"
    )
    p2 = dexec(["python", "-c", test], timeout=60)
    if p2 is None or p2.returncode != 0:
        failures.append(f"shelve unpickle test FAILED: {(p2.stderr or '')[-200:] if p2 else 'timeout'}")
    else:
        print(f"    unpickle OK: {p2.stdout.strip()}")


def check_image_lag():
    p = run(["docker", "image", "inspect", IMAGE, "--format", "{{.Id}}"], timeout=15)
    if p is None or p.returncode != 0:
        warns.append("local image not present")
        return
    local = p.stdout.strip()[:19]
    q = run(["docker", "manifest", "inspect", IMAGE], timeout=20)
    remote = ""
    if q and q.returncode == 0:
        try:
            remote = json.loads(q.stdout)["config"]["digest"][:19]
        except Exception:
            pass
    running = run(["docker", "inspect", CONTAINER, "--format", "{{.Image}}"], timeout=15)
    run_img = running.stdout.strip()[:19] if running and running.returncode == 0 else "?"
    print(f"[5] image: local={local} running={run_img} remote={remote or 'unavailable'}")
    if remote and run_img and run_img != remote:
        warns.append("running container image != remote :latest — deploy lag or stale recreate")


def main():
    ok = check_container()
    if ok is not False:
        check_logs()
        check_reduce()
        check_shelve()
    check_image_lag()
    print()
    for w in warns:
        print(f"WARN: {w}")
    for f in failures:
        print(f"FAIL: {f}")
    if failures:
        print(f"\nRESULT: FAIL ({len(failures)} failures, {len(warns)} warnings)")
        return 1
    print(f"\nRESULT: {'PASS' if not warns else 'PASS-WITH-WARNINGS'} ({len(warns)} warnings)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
