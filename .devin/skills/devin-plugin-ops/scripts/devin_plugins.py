#!/usr/bin/env python3
"""devin_plugins.py — audit/enforce the free-only plugin policy via devin CLI.

--audit (default): list installed plugins, flag any on the denied list.
--fix: remove denied plugins account-wide (--yes, no interaction).
Exits 1 when denied plugins are present (after --fix: if removal failed).
Windows-side script — the devin CLI + plugin store live on Windows.
"""
import json
import re
import subprocess
import sys

NODE = r"C:\Program Files\nodejs\node.exe"
DEVIN_JS = r"C:\Users\tbaltzakis\AppData\Roaming\npm\node_modules\devin\bin\devin.js"
DENIED = {"perplexity", "corridor", "contentsquare", "windsor-ai"}


def run(*args):
    return subprocess.run([NODE, DEVIN_JS, "plugins", *args],
                          capture_output=True, text=True, timeout=120)


def installed():
    # Console encoding mangles the bullet char — never anchor on it.
    # Indented lines under the header look like "<bullet> <name> <version>";
    # strip leading non-word chars whatever they are.
    out = run("list").stdout
    names = []
    for line in out.splitlines():
        if not line[:1] in (" ", "\t"):
            continue
        stripped = re.sub(r"^[^\w]+", "", line.strip())
        if stripped:
            names.append(stripped.split()[0])
    return names


def main():
    fix = "--fix" in sys.argv
    have = installed()
    bad = sorted(DENIED & set(have))
    print(json.dumps({"installed": len(have), "denied_present": bad}))
    if not bad:
        return 0
    if not fix:
        print("denied plugins present — rerun with --fix to remove", file=sys.stderr)
        return 1
    failed = []
    for name in bad:
        r = run("remove", name, "--yes")
        ok = "Removed" in (r.stdout + r.stderr)
        print(("removed" if ok else "FAILED") + " " + name)
        if not ok:
            failed.append(name)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
