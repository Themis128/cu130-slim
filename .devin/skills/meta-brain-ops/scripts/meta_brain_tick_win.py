#!/usr/bin/env python3
"""meta_brain_tick_win.py — Windows-side meta-brain tick wrapper.

Spawned by schtasks MetaBrainTick every 2h. Reaches the estate through
wsl.exe / UNC / the mesh's own lanes.

Spawn design (2026-12-11 rewrite — fixes three verified failure modes):
- node.exe + devin.js DIRECTLY, never the devin.cmd batch shim — the shim
  goes through cmd.exe (8191-char line ceiling, "The command line is too
  long") and adds a cmd layer that orphans the real child.
- stdout/stderr to FILES, never PIPEs — devin.js spawns devin.exe as a
  detached grandchild that inherits pipe handles, so capture_output hangs
  forever even after the timeout kill (pipe never reaches EOF).
- CREATE_NO_WINDOW — pythonw spawning console apps allocates a visible
  conhost flash otherwise (popup-free-host rule).
- Timeout enforcement via taskkill /T /F — kills the whole tree, since
  killing the direct child alone leaves node/devin.exe running.

CROSS-LANE COHERENCE (2026-12-11): the WSL cron lane and this Windows
schtasks lane are BOTH armed as mutual backup (WSL egress blackholes heal
and recur). Lock + state + log live on the SHARED Windows filesystem inside
a mkdir-atomic per-slot claim dir — the only primitive coherent across
drvfs + NTFS. Whichever lane fires first owns the slot; the other skips.
The claim intentionally persists for the whole 2h slot even after a fast
IDLE tick, so the backup lane never reruns the same tick minutes later.
Never two brains at once, across BOTH lanes.

Guards: per-slot mkdir-atomic claim, positive-auth evidence, quota circuit
breaker, timeout, TG on hard failure.
"""
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
STATE = HOME / ".local" / "state" / "meta-brain"
STATE.mkdir(parents=True, exist_ok=True)
LOG = STATE / "meta-brain-tick.log"
BACKOFF = STATE / "quota-backoff"
OUT = STATE / "last-tick-out.txt"
TIMEOUT_S = 2400
MODEL = os.environ.get("META_BRAIN_MODEL", "swe-2-1-medium")
PERMISSION_MODE = os.environ.get("META_BRAIN_PERMISSION_MODE", "dangerous")

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
SPAWN_FLAGS = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP

NODE = Path(r"C:\Program Files\nodejs\node.exe")
DEVIN_JS = HOME / "AppData" / "Roaming" / "npm" / "node_modules" / "devin" / "bin" / "devin.js"
DEVIN_CMD = HOME / "AppData" / "Roaming" / "npm" / "devin.cmd"  # legacy fallback only

WORKDIR = HOME / "cu130-slim"  # Windows checkout; skill/rule library + git-tracked serena memories
PROMPT_CANDIDATES = [
    HOME / "scripts" / "meta_brain_tick.prompt.md",
    WORKDIR / ".devin" / "skills" / "meta-brain-ops" / "scripts" / "meta_brain_tick.prompt.md",
    HOME / "meta-brain-build" / "scripts" / "meta_brain_tick.prompt.md",
]


def devin_argv(*rest):
    """Direct node lane preferred; devin.cmd batch shim only as fallback."""
    if NODE.exists() and DEVIN_JS.exists():
        return [str(NODE), str(DEVIN_JS), *rest]
    return [str(DEVIN_CMD), *rest]


def log(msg):
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}"
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def tg(severity, text):
    """Relay via the WSL tg lane (token lives in ~/cu130-slim/.env there)."""
    try:
        subprocess.run(
            ["wsl.exe", "-d", "Ubuntu-24.04", "--exec", "bash", "-c",
             f"cd ~/cu130-slim && python3 ~/scripts/tg_alert.py {severity} {subprocess.list2cmdline([text])}"],
            capture_output=True, timeout=60, creationflags=SPAWN_FLAGS,
        )
    except Exception:
        pass


def tree_kill(pid):
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                       capture_output=True, timeout=30, creationflags=SPAWN_FLAGS)
    except Exception:
        pass


def claim_slot() -> tuple[Path | None, int]:
    """Claim this 2h UTC slot across both schedulers.

    One brain per slot estate-wide: the Windows-hosted state dir is visible
    to both lanes, so an atomic mkdir there is the cross-platform mutex.
    The claim intentionally persists for the whole slot even after a fast
    IDLE tick — otherwise the backup lane firing a few minutes later would
    rerun the same tick and burn duplicate quota. Claims from previous
    slots are pruned opportunistically.
    """
    slot = int(time.time() // 7200)
    claim = STATE / f"cross-lane-claim-{slot}"
    try:
        claim.mkdir()
    except FileExistsError:
        return None, slot
    try:
        (claim / "owner").write_text(
            f"lane=windows\npid={os.getpid()}\ntime={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n",
            encoding="utf-8",
        )
    except OSError:
        pass
    for old in STATE.glob("cross-lane-claim-*"):
        if old == claim or not old.is_dir():
            continue
        shutil.rmtree(old, ignore_errors=True)
    return claim, slot


def main():
    log("--- tick start (windows lane) ---")

    claim, slot = claim_slot()
    if claim is None:
        log(f"cross-lane claim exists for slot {slot} — skip")
        return 0

    # The claim persists once a brain was actually SPAWNED (keep_claim), so
    # the backup lane cannot rerun the slot. Lane-local pre-spawn aborts
    # release it — a dead lane must not block the healthy backup lane.
    keep_claim = False
    try:
        # quota circuit breaker: 12h
        if BACKOFF.exists():
            age = time.time() - BACKOFF.stat().st_mtime
            if age < 43200:
                log(f"quota backoff active ({int((43200 - age) / 60)}min left) — skip")
                return 0
            BACKOFF.unlink()

        if not NODE.exists() and not DEVIN_CMD.exists():
            log("FATAL: devin binary not found (no node lane, no devin.cmd)")
            return 1

        try:
            auth = subprocess.run(devin_argv("auth", "status"), capture_output=True, text=True,
                                  timeout=60, creationflags=SPAWN_FLAGS)
            auth_out = (auth.stdout or "") + (auth.stderr or "")
        except Exception as e:
            auth_out = ""
            log(f"auth check error: {e}")
        if not auth_out.strip() or "not logged in" in auth_out.lower():
            log("devin not logged in — tick aborted")
            return 1

        prompt_file = next((p for p in PROMPT_CANDIDATES if p.exists()), None)
        if not prompt_file:
            log("FATAL: prompt file missing")
            return 1
        if not WORKDIR.exists():
            log(f"FATAL: workdir {WORKDIR} missing")
            return 1

        lane = "node-direct" if NODE.exists() and DEVIN_JS.exists() else "devin.cmd-fallback"
        log(f"spawning meta-brain tick [{lane}] (model {MODEL}, permission {PERMISSION_MODE})")
        env = dict(os.environ)
        env["DEVIN_MODEL"] = MODEL
        rc = 1
        try:
            with open(OUT, "w", encoding="utf-8", errors="replace") as outfh:
                keep_claim = True
                proc = subprocess.Popen(
                    devin_argv("--print", "--prompt-file", str(prompt_file),
                               "--model", MODEL,
                               "--permission-mode", PERMISSION_MODE,
                               "--respect-workspace-trust", "false"),
                    stdout=outfh, stderr=subprocess.STDOUT,
                    cwd=str(WORKDIR), env=env, creationflags=SPAWN_FLAGS,
                )
                try:
                    rc = proc.wait(timeout=TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    log(f"tick timeout {TIMEOUT_S}s — tree-killing pid {proc.pid}")
                    tree_kill(proc.pid)
                    try:
                        proc.wait(timeout=30)
                    except Exception:
                        pass
                    rc = 124
        except Exception as e:
            log(f"spawn error: {e}")
            return 1

        try:
            out = OUT.read_text(encoding="utf-8", errors="replace")
        except Exception:
            out = ""
        log(f"tick done rc={rc} outlen={len(out)}")

        if re.search(r"out_of_quota|insufficient.{0,20}quota|quota exceeded", out, re.I):
            BACKOFF.write_text(str(time.time()))
            log("QUOTA hit — backoff armed 12h")
            tg("ops", "meta-brain: Devin quota exhausted — ticks backing off 12h")

        m = re.search(r"^TICK-STATUS: *(\w+)", out, re.M)
        status = m.group(1) if m else "none"
        m = re.search(r"^TICK-SUMMARY: *(.*)", out, re.M)
        summary = m.group(1).strip() if m else "none"
        log(f"tick-status={status} summary={summary[:200]}")

        if rc not in (0, 124):
            tail = out[-300:].replace("\n", " ") if out else "no output"
            tg("ops", f"meta-brain tick FAILED rc={rc} — {tail}")
        elif status == "none" and rc == 0:
            log("WARN: tick completed but emitted no TICK-STATUS — prompt contract broken?")
        return 0
    finally:
        if not keep_claim:
            shutil.rmtree(claim, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
