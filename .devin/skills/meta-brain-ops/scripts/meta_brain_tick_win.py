#!/usr/bin/env python3
"""meta_brain_tick_win.py — Windows-side meta-brain tick wrapper.

Spawned by schtasks MetaBrainTick every 2h. The WSL lane is dead for the
devin CLI because server.codeium.com (control plane) is unreachable from
inside WSL (data-plane blackhole, verified 2026-12-11) while Windows reaches
it fine — so the brain tick runs Windows-native and reaches the estate
through wsl.exe / UNC / the mesh's own lanes.

Guards (same contract as the WSL wrapper): lockfile, positive-auth evidence,
quota circuit breaker, timeout, TG on hard failure. Never two brains at once.
"""
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
LOGDIR = HOME / "logs"
STATE = HOME / ".local" / "state" / "meta-brain"
LOGDIR.mkdir(parents=True, exist_ok=True)
STATE.mkdir(parents=True, exist_ok=True)
LOG = LOGDIR / "meta-brain-tick.log"
LOCK = STATE / "tick.lock"
BACKOFF = STATE / "quota-backoff"
OUT = STATE / "last-tick-out.txt"
TIMEOUT_S = 1500
MODEL = os.environ.get("META_BRAIN_MODEL", "swe-2-1-medium")

WORKDIR = HOME / "cu130-slim"  # Windows checkout; skill/rule library + git-tracked serena memories
PROMPT_CANDIDATES = [
    HOME / "scripts" / "meta_brain_tick.prompt.md",
    WORKDIR / ".devin" / "skills" / "meta-brain-ops" / "scripts" / "meta_brain_tick.prompt.md",
    HOME / "meta-brain-build" / "scripts" / "meta_brain_tick.prompt.md",
]

DEVIN_CANDIDATES = [
    HOME / "AppData" / "Roaming" / "npm" / "devin.cmd",
]


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}"
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def tg(severity: str, text: str) -> None:
    """Relay via the WSL tg lane (token lives in ~/cu130-slim/.env there)."""
    try:
        subprocess.run(
            ["wsl.exe", "-d", "Ubuntu-24.04", "--exec", "bash", "-c",
             f"cd ~/cu130-slim && python3 ~/scripts/tg_alert.py {severity} {subprocess.list2cmdline([text])}"],
            capture_output=True, timeout=60,
        )
    except Exception:
        pass


def main() -> int:
    log("--- tick start (windows lane) ---")

    # lock — exclusive create, stale after 2h
    if LOCK.exists() and (time.time() - LOCK.stat().st_mtime) < 7200:
        log("another tick active — skip")
        return 0
    LOCK.write_text(str(os.getpid()))

    try:
        # quota circuit breaker: 12h
        if BACKOFF.exists():
            age = time.time() - BACKOFF.stat().st_mtime
            if age < 43200:
                log(f"quota backoff active ({int((43200-age)/60)}min left) — skip")
                return 0
            BACKOFF.unlink()

        devin = next((str(p) for p in DEVIN_CANDIDATES if p.exists()), None)
        if not devin:
            log("FATAL: devin binary not found")
            return 1

        try:
            auth = subprocess.run([devin, "auth", "status"], capture_output=True, text=True, timeout=60)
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
        prompt = prompt_file.read_text(encoding="utf-8")

        if not WORKDIR.exists():
            log(f"FATAL: workdir {WORKDIR} missing")
            return 1

        log(f"spawning meta-brain tick via {devin} (model {MODEL})")
        env = dict(os.environ)
        env["DEVIN_MODEL"] = MODEL
        try:
            proc = subprocess.run(
                [devin, "--print", prompt, "--model", MODEL,
                 "--permission-mode", "smart",
                 "--respect-workspace-trust", "false"],
                capture_output=True, text=True, timeout=TIMEOUT_S,
                cwd=str(WORKDIR), env=env, encoding="utf-8", errors="replace",
            )
            out = (proc.stdout or "") + "\n---stderr---\n" + (proc.stderr or "")
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            out = "TICK TIMEOUT"
            rc = 124
        OUT.write_text(out, encoding="utf-8", errors="replace")
        log(f"tick done rc={rc}")

        if re.search(r"out_of_quota|insufficient.{0,20}quota|quota exceeded", out, re.I):
            BACKOFF.write_text(str(time.time()))
            log("QUOTA hit — backoff armed 12h")
            tg("ops", "meta-brain: Devin quota exhausted — ticks backing off 12h")

        m = re.search(r"^TICK-STATUS: *(\w+)", out, re.M)
        status = m.group(1) if m else "none"
        m = re.search(r"^TICK-SUMMARY: *(.*)", out, re.M)
        summary = m.group(1).strip() if m else "none"
        log(f"tick-status={status} summary={summary}")

        if rc not in (0, 124):
            tg("ops", f"meta-brain tick FAILED rc={rc} — see meta-brain-tick.log")
        return 0
    finally:
        try:
            LOCK.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
