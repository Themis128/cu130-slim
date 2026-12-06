#!/usr/bin/env python3
"""Trigger the canonical IntraVox approvals-index refresh from the host.

Thin lane — the renderer is ``refresh_approvals_index`` in
``app/services/agency_pipeline.py`` (it fires automatically on every
decision path: Slack buttons, admin API, IntraVox token link). This
script exists for the two cases automation can't reach:

- a proposal status flipped directly in psql (no API call → no refresh)
- the page drifted and a forced re-render is wanted now

It execs the canonical function inside social-api, so the page always
comes out of one writer.

Usage: approvals_index_sync.py
"""

import subprocess
import sys

PY = (
    "import asyncio\n"
    "from app.services.agency_pipeline import refresh_approvals_index\n"
    "from app.worker._async import get_session_factory\n"
    "async def go():\n"
    "    async with get_session_factory()() as db:\n"
    "        await refresh_approvals_index(db)\n"
    "asyncio.run(go())\n"
    "print('approvals index refreshed')\n"
)


def main() -> None:
    r = subprocess.run(
        ["docker", "exec", "-w", "/app", "social-api", "python", "-c", PY],
        capture_output=True,
        text=True,
        timeout=120,
    )
    sys.stdout.write(r.stdout)
    sys.stderr.write(r.stderr)
    sys.exit(r.returncode)


if __name__ == "__main__":
    main()
