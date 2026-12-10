#!/usr/bin/env python3
"""beat_doctor.py — read-only celery-beat health diagnostic.

Checks container state, crash-loop log signatures, due-task dispatch
evidence, __reduce__ presence in the running image, shelve file
ownership, and a real shelve unpickle test inside the backend image.

Exit 0 = healthy, 1 = at least one FAIL (WARNs don't fail).
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time

CONTAINER = "celery-beat"
SCHEDULE_PATH = "/var/lib/celerybeat/celerybeat-schedule"
APP_USER_UID = 1001
CRASH_RE = re.compile(
    r"CRITICAL|TypeError|Permission denied|_gdbm\.error|Traceback", re.I
)
DUE_RE = re.compile(r"Scheduler: Sending due task (\S+)")

fails: list[str] = []
warns: list[str] = []


def sh(cmd: list[str], timeout: int = 60) -> tuple[int, str, str]:
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def ok(msg: str) -> None:
    print(f"  PASS  {msg}")


def warn(msg: str) -> None:
    warns.append(msg)
    print(f"  WARN  {msg}")


def fail(msg: str) -> None:
    fails.append(msg)
    print(f"  FAIL  {msg}")


def section(title: str) -> None:
    print(f"\n== {title}")


def inspect() -> dict:\n    rc, out, err = sh(["docker", "inspect", CONTAINER, "--format",
                       "{{json .}}"])
    if rc != 0:
        fail(f"{CONTAINER} not found: {err.strip()}")
        sys.exit(1)
    return json.loads(out)


def container_state(info: dict) -> None:
    section("container")
    state = info["State"]
    restarts = info.get("RestartCount", 0)
    print(f"  status={state.get('Status')} health={state.get('Health', {}).get('Status', 'n/a')} "
          f"restarts={restarts} started={state.get('StartedAt', '?')[:19]}")
    if state.get("Status") != "running":
        fail(f"container not running (status={state.get('Status')})")
    elif restarts > 10:
        fail(f"RestartCount={restarts} — crash-looping")
    elif restarts > 0:
        warn(f"RestartCount={restarts}")
    else:
        ok("container running, no restarts")


def beat_volume(info: dict) -> str | None:
    for m in info.get("Mounts", []):
        if "celerybeat" in (m.get("Destination") or ""):
            return m.get("Name")
    return None


def log_scan() -> None:
    section("logs (last 10m)")
    rc, out, _ = sh(["docker", "logs", CONTAINER, "--since", "10m"], timeout=30)
    if rc != 0:
        fail(f"docker logs failed (container down?): {_}")
        return
    lines = out.splitlines()
    crashes = [l for l in lines if CRASH_RE.search(l)]
    dues = [l for l in lines if DUE_RE.search(l)]
    if crashes:
        fail(f"{len(crashes)} crash/error lines; last: {crashes[-1].strip()[:160]}")
    else:
        ok("no crash signatures in last 10m")
    if dues:
        ok(f"due tasks dispatching; last: {DUE_RE.search(dues[-1]).group(1)}")
    else:
        warn("no 'Sending due task' lines in last 10m (may just be idle)")


def reduce_check() -> None:
    section("running code")
    rc, out, err = sh(["docker", "exec", CONTAINER, "grep", "-c", "__reduce__",
                       "/app/app/worker/schedules.py"])
    if rc != 0:
        warn(f"could not grep schedules.py in container: {err.strip()[:120]}")
        return
    n = out.strip()
    if n == "0":
        fail("schedules.py in running container has NO __reduce__ "
             "(pre-#3355 image or unpatched)")
    else:
        ok(f"__reduce__ present x{n} in running schedules.py")


def shelve_check(info: dict) -> None:
    section("shelve")
    vol = beat_volume(info)
    if not vol:
        fail("no celerybeat volume mount found on container")
        return
    # file presence + ownership via helper container (works even if beat is down)
    image = info["Config"]["Image"]
    rc, out, err = sh([
        "docker", "run", "--rm", "--user", "root",
        "-v", f"{vol}:/data", image,
        "sh", "-c", f"ls -la /data/ | grep -i celerybeat; "
                   f"stat -c '%u:%g %s %n' /data/celerybeat-schedule* 2>/dev/null",
    ], timeout=60)
    if rc != 0 or "celerybeat" not in out:
        warn(f"shelve file not found in volume {vol} (fresh start or "
             f"schedule path differs): {out.strip()[:120]}")
        return
    print("  " + "\n  ".join(out.splitlines()[:4]))
    m = re.search(r"(\d+):(\d+)\s+(\d+)\s+/data/celerybeat-schedule", out)
    if m:
        uid = int(m.group(1))
        if uid != APP_USER_UID:
            fail(f"shelve owned by uid {uid}, beat runs as {APP_USER_UID} "
                 "→ Permission denied crash-loop")
        else:
            ok(f"shelve owned by app uid {uid} ({m.group(3)} bytes)")
    # unpickle test inside backend image with code + volume mounted
    backend = "/home/tbaltzakis/cu130-slim/social-automation/backend"
    rc, out, err = sh([
        "docker", "run", "--rm",
        "-v", f"{vol}:/var/lib/celerybeat",
        "-v", f"{backend}:/app",
        "-w", "/app", image,
        "python", "-c",
        "import shelve,sys\n"
        "s=shelve.open('/var/lib/celerybeat/celerybeat-schedule')\n"
        "e=s.get('entries',{})\n"
        "print(f'ENTRIES={len(e)}')\n"
        "for k,v in e.items(): _=v.schedule\n"
        "print('UNPICKLE_OK')\n",
    ], timeout=90)
    if "UNPICKLE_OK" in out:
        ok(f"shelve unpickles: {out.split('ENTRIES=')[-1].split()[0]} entries")
    else:
        tail = (err or out).strip().splitlines()
        fail(f"shelve unpickle FAILED (this crash-loops beat): "
             f"{tail[-1][:160] if tail else '?'}")


def image_lag() -> None:
    section("deploy lag")
    info_img = sh(["docker", "inspect", CONTAINER, "--format",
                   "{{.Image}}"])[1].strip()
    rc, out, _ = sh(["docker", "manifest", "inspect",
                     "ghcr.io/themis128/cu130-slim:social-backend-latest"],
                    timeout=30)
    remote = "?"
    if rc == 0:
        try:
            d = json.loads(out)
            remote = (d.get("config", {}).get("digest")
                      or d.get("manifests", [{}])[0].get("digest", "?"))
        except Exception:
            pass
    print(f"  local={info_img[:19]} remote={remote[:19]}")
    if remote != "?" and not info_img.endswith(remote.replace("sha256:", "")) \
            and remote not in info_img:
        warn("running image != remote :latest — sync will recreate "
             "on next */30 tick")
    else:
        ok("running image matches remote :latest")


def deploy_lock() -> None:
    section("deploy lock")
    rc, out, _ = sh(["cat", "/home/tbaltzakis/cu130-slim/.deploy.lock"])
    if rc == 0 and out.strip():
        warn(f".deploy.lock held: {out.strip()[:120]} — sync ticks skip")
    else:
        ok("no deploy lock")


def main() -> int:
    print(f"beat_doctor {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}")
    info = inspect()
    container_state(info)
    log_scan()
    reduce_check()
    shelve_check(info)
    image_lag()
    deploy_lock()
    print(f"\n== verdict: {len(fails)} FAIL, {len(warns)} WARN")
    for f in fails:
        print(f"  FAIL {f}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
