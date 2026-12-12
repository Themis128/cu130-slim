#!/usr/bin/env python3
"""mounts_data_heal.py — conservative auto-heal for stale Docker Desktop
WSL-integration persisted bind-mount entries.

Failure class researched upstream (docker/desktop-feedback#695,
docker/for-win StackOverflow lane): /var/lib/docker-desktop/mounts.data inside
the integrated distro can retain bind-mount sources that no longer exist or
can no longer be automounted. On proxy startup restoreMounts then dies with
"timed out waiting for <path> to be automounted" or mkdir/permission errors,
taking the whole WSL integration down even though Docker Desktop itself is up.

This script is deliberately narrow:
  * it acts only when the recent dd-user-distro-proxy journal contains a
    restoreMounts/automount failure signature;
  * it never touches critical runtime mounts (/run/docker.sock etc.);
  * it removes only entries that are explicitly implicated by the failure
    log or whose source path is missing/broken;
  * it backs up mounts.data before every write and restarts only the
    user-distro proxy unit.

Modes:
  status   — report current mounts.data and recent failure signatures
  dry-run  — print the exact entries that would be removed
  heal     — apply the conservative cleanup (default)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MOUNTS = Path("/var/lib/docker-desktop/mounts.data")
UNIT = "dd-user-distro-proxy.service"
STATE_DIR = Path.home() / ".local/state/mounts-data-heal"
STATE = STATE_DIR / "state.json"
LOG = Path.home() / "logs/mounts-data-heal.log"
TG = Path.home() / "cu130-slim/.devin/skills/telegram-alert-ops/scripts/tg_alert.py"
COOLDOWN_S = 1800

# These are legitimate integration/runtime mounts. Never remove them even if
# a transient startup timeout names them; losing them breaks Docker itself.
PROTECTED = {
    "/run/docker.sock",
    "/var/run/docker.sock",
}

# WSLg runtime sockets are ephemeral per-boot objects. Persisted references
# were the documented docker/desktop-feedback#695 failure class and are safe
# to prune when implicated.
EPHEMERAL_PREFIXES = (
    "/mnt/wslg/",
)

FAIL_PAT = re.compile(
    r"restoreMounts: ensure ready failed|timed out waiting for\s+(\S+)\s+to be automounted|"
    r"mkdir\s+(\S+):\s+permission denied|AddMount: ensure ready failed",
    re.I,
)
WAIT_PAT = re.compile(r"timed out waiting for\s+(\S+)\s+to be automounted", re.I)
MKDIR_PAT = re.compile(r"mkdir\s+(\S+):\s+permission denied", re.I)


def run(argv: list[str], timeout: int = 20, input_text: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(argv, input=input_text, text=True, capture_output=True, timeout=timeout)


def sudo(argv: list[str], timeout: int = 20, input_text: str | None = None) -> subprocess.CompletedProcess:
    return run(["sudo", "-n", *argv], timeout=timeout, input_text=input_text)


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}"
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    print(line)


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2, sort_keys=True))


def alert(msg: str) -> None:
    if not TG.exists():
        return
    try:
        run(["python3", str(TG), "P2", msg], timeout=30)
    except Exception as exc:
        log(f"telegram alert failed: {exc}")


def read_mounts() -> list[str]:
    cp = sudo(["cat", str(MOUNTS)], timeout=15)
    if cp.returncode != 0:
        raise RuntimeError((cp.stderr or cp.stdout).strip() or "cannot read mounts.data")
    return cp.stdout.splitlines()


def write_mounts(lines: list[str]) -> None:
    payload = "\n".join(lines) + ("\n" if lines else "")
    with tempfile.NamedTemporaryFile("w", delete=False) as tmp:
        tmp.write(payload)
        tmp_path = tmp.name
    try:
        cp = sudo(["sh", "-c", f"cat {tmp_path} > {MOUNTS} && chmod 0644 {MOUNTS} && chown root:root {MOUNTS}"], timeout=15)
        if cp.returncode != 0:
            raise RuntimeError((cp.stderr or cp.stdout).strip() or "cannot write mounts.data")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def parse_entries(lines: list[str]) -> list[dict]:
    entries = []
    for idx, raw in enumerate(lines):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        src = line.split(":", 1)[0]
        entries.append({"idx": idx, "raw": raw, "source": src})
    return entries


def recent_journal(minutes: int = 20) -> str:
    cp = sudo([
        "journalctl", "-u", UNIT, "--no-pager", "-o", "cat",
        "--since", f"-{minutes}min",
    ], timeout=25)
    if cp.returncode != 0:
        # Non-fatal: journald vacuuming or unit absence should not become a
        # destructive signal. Return empty and let status report no-action.
        return ""
    return cp.stdout


def implicated_paths(journal: str) -> set[str]:
    paths: set[str] = set()
    for pat in (WAIT_PAT, MKDIR_PAT):
        for match in pat.finditer(journal):
            paths.add(match.group(1).rstrip(".,;"))
    return paths


def source_state(src: str) -> str:
    """missing|broken-symlink|ephemeral|present"""
    if src.startswith(EPHEMERAL_PREFIXES):
        return "ephemeral"
    if os.path.islink(src) and not os.path.exists(src):
        return "broken-symlink"
    if not os.path.lexists(src):
        return "missing"
    return "present"


def choose_candidates(entries: list[dict], journal: str) -> tuple[list[dict], list[str]]:
    """Return (candidates, reasons). Conservative rules."""
    if not FAIL_PAT.search(journal):
        return [], []
    implicated = implicated_paths(journal)
    candidates = []
    reasons = []
    for ent in entries:
        src = ent["source"]
        if src in PROTECTED:
            continue
        state = source_state(src)
        why = None
        if src in implicated and state == "ephemeral":
            why = "implicated ephemeral WSLg mount"
        elif src in implicated and state in {"missing", "broken-symlink"}:
            why = f"implicated {state} source"
        elif state in {"missing", "broken-symlink"}:
            why = f"{state} source during restoreMounts failure"
        if why:
            ent2 = dict(ent)
            ent2["why"] = why
            ent2["state"] = state
            candidates.append(ent2)
            reasons.append(f"{src}: {why}")
    return candidates, reasons


def backup_mounts() -> str:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    backup = f"{MOUNTS}.bak-{stamp}"
    cp = sudo(["cp", "-a", str(MOUNTS), backup], timeout=15)
    if cp.returncode != 0:
        raise RuntimeError((cp.stderr or cp.stdout).strip() or "backup failed")
    return backup


def proxy_active() -> bool:
    cp = sudo(["systemctl", "is-active", UNIT], timeout=10)
    return cp.stdout.strip() == "active"


def restart_proxy() -> None:
    cp = sudo(["systemctl", "restart", UNIT], timeout=30)
    if cp.returncode != 0:
        raise RuntimeError((cp.stderr or cp.stdout).strip() or "proxy restart failed")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", nargs="?", default="heal", choices=["status", "dry-run", "heal"])
    ap.add_argument("--force", action="store_true", help="ignore cooldown (still requires failure signature)")
    args = ap.parse_args()

    try:
        lines = read_mounts()
    except Exception as exc:
        log(f"no-action: cannot read {MOUNTS}: {exc}")
        return 0 if args.mode == "status" else 1

    entries = parse_entries(lines)
    journal = recent_journal()
    candidates, reasons = choose_candidates(entries, journal)
    implicated = sorted(implicated_paths(journal))

    if args.mode == "status":
        print(f"mounts_entries={len(entries)} failure_signature={'yes' if FAIL_PAT.search(journal) else 'no'}")
        print(f"implicated_paths={implicated}")
        print(f"candidates={len(candidates)}")
        for c in candidates:
            print(f"candidate {c['source']} :: {c['why']}")
        return 0

    if not candidates:
        log("no-action: no conservative stale mounts.data candidates")
        return 0

    state = load_state()
    now = time.time()
    if args.mode == "heal" and not args.force and now - float(state.get("last_heal", 0)) < COOLDOWN_S:
        log("no-action: cooldown active")
        return 0

    remove_idx = {c["idx"] for c in candidates}
    kept = [line for i, line in enumerate(lines) if i not in remove_idx]

    if args.mode == "dry-run":
        for c in candidates:
            print(f"would-remove {c['source']} :: {c['why']}")
        print(f"entries {len(lines)} -> {len(kept)}")
        return 0

    try:
        backup = backup_mounts()
        write_mounts(kept)
        restart_proxy()
        time.sleep(8)
        ok = proxy_active()
    except Exception as exc:
        log(f"heal failed: {exc}")
        alert(f"mounts.data auto-heal FAILED: {exc}. Backup was taken before write when possible; investigate dd-user-distro-proxy.")
        return 1

    state["last_heal"] = now
    state["last_backup"] = backup
    state["last_removed"] = [c["source"] for c in candidates]
    save_state(state)
    msg = (
        f"mounts.data auto-heal removed {len(candidates)} stale persisted mount entr"
        f"{'y' if len(candidates) == 1 else 'ies'} ({', '.join(c['source'] for c in candidates)[:220]}); "
        f"backup {backup}; proxy active={ok}"
    )
    log(msg)
    alert(msg if ok else msg + " — proxy NOT active yet, watch engine recovery")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
