#!/usr/bin/env python3
"""Union-sync the two .serena/memories stores (Windows checkout <-> WSL checkout).

The serena memory stores live in two diverged checkouts:
  Windows: C:\\Users\\tbaltzakis\\cu130-slim\\.serena\\memories
           (what the serena MCP + the Windows meta-brain lane read)
  WSL:     \\\\wsl.localhost\\Ubuntu-24.04\\home\\tbaltzakis\\cu130-slim\\.serena\\memories
           (what the WSL tick lane + in-stack agents read)

Git is the eventual reconciliation path, but uncommitted writes on either
side stay invisible to the other lane. This script closes that gap:
every *.md present on exactly one side is copied to the other; files that
exist on both sides but differ resolve by newest mtime (copy newer->older).
Nothing is ever deleted. This is file parity only; git propagation of the
canonical WSL store is the separate `serena_memory_git_sync.py` lane.

Run hidden (pythonw, schtasks SerenaMemSync every 30min). Writes one log
line per pass to C:\\Users\\tbaltzakis\\logs\\serena-mem-sync.log.
Exit: 0 synced (or nothing to do), 2 WSL side unreachable.
"""
import hashlib
import os
import shutil
import sys
from datetime import datetime, timezone

WIN = r"C:\Users\tbaltzakis\cu130-slim\.serena\memories"
WSL = r"\\wsl.localhost\Ubuntu-24.04\home\tbaltzakis\cu130-slim\.serena\memories"
LOG = r"C:\Users\tbaltzakis\logs\serena-mem-sync.log"
LOG_CAP = 512 * 1024


def log(msg):
    line = f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {msg}\n"
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        if os.path.exists(LOG) and os.path.getsize(LOG) > LOG_CAP:
            with open(LOG, "rb") as f:
                f.seek(-LOG_CAP // 2, os.SEEK_END)
                tail = f.read().split(b"\n", 1)[-1]
            with open(LOG, "wb") as f:
                f.write(tail)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass
    sys.stdout.write(line)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def listing(root):
    try:
        return {n for n in os.listdir(root) if n.lower().endswith(".md")}
    except OSError:
        return None


def main():
    win_names = listing(WIN)
    wsl_names = listing(WSL)
    if wsl_names is None:
        log("WARN wsl store unreachable — skipped (UNC flake is transient)")
        return 2
    if win_names is None:
        log("WARN windows store missing — skipped")
        return 2

    w2w = w2l = resolved = 0
    drift = []
    for name in sorted(win_names | wsl_names):
        wp, lp = os.path.join(WIN, name), os.path.join(WSL, name)
        in_w, in_l = name in win_names, name in wsl_names
        try:
            if in_w and not in_l:
                shutil.copy2(wp, lp)
                w2l += 1
                drift.append(f"win->wsl {name}")
            elif in_l and not in_w:
                shutil.copy2(lp, wp)
                w2w += 1
                drift.append(f"wsl->win {name}")
            elif sha256(wp) != sha256(lp):
                if os.path.getmtime(lp) > os.path.getmtime(wp):
                    shutil.copy2(lp, wp)
                    drift.append(f"wsl->win {name} (newer)")
                else:
                    shutil.copy2(wp, lp)
                    drift.append(f"win->wsl {name} (newer)")
                resolved += 1
        except OSError as e:
            drift.append(f"FAIL {name}: {e}")
    total = w2w + w2l + resolved
    if total:
        log(f"SYNC drift={total} win->wsl={w2l} wsl->win={w2w} conflicts={resolved} :: "
            + "; ".join(drift[:8]) + (" …" if len(drift) > 8 else ""))
    else:
        log(f"OK counts win={len(win_names)} wsl={len(wsl_names)} — no drift")
    return 0


if __name__ == "__main__":
    sys.exit(main())
