#!/usr/bin/env python3
"""serena_brain_sync — journal serena memories into company_brain.

Closed-loop wiring: serena memories (orders, findings, directives, scan
results) are written into company_brain.remember() inside the social-api
container, so central-brain-daily (06:30) and every worker recall() inherits
estate knowledge. Idempotent per memory-file content hash.

Lane: docker exec into social-api (the brain is a Chroma-backed in-process
service, not a REST endpoint — verified against app/services/company_brain.py).
"""
import base64
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

SERENA_MEMORIES = Path(os.environ.get("SERENA_MEMORIES_DIR", ".serena/memories"))
STATE = Path(os.environ.get("SBS_STATE", os.path.expanduser("~/.serena_brain_sync_state.json")))
CONTAINER = os.environ.get("SOCIAL_API_CONTAINER", "social-api")

REMOTE_SNIPPET = """
import asyncio, base64, json, sys
from app.services.company_brain import remember
from app.db.session import async_session_maker
from sqlalchemy import select
from app.models.user import Team

payload = json.loads(base64.b64decode(sys.stdin.read()).decode())

async def main():
    async with async_session_maker() as db:
        team = (await db.execute(select(Team).order_by(Team.created_at))).scalars().first()
        if team is None:
            print("no-team")
            return
        results = []
        for key, text in payload.items():
            ok = await remember(team.id, f"serena:{key}", text, {"source": "serena", "kind": "memory", "key": key})
            results.append((key, ok))
    print(json.dumps(results))

asyncio.run(main())
"""


def sync() -> int:
    if not SERENA_MEMORIES.is_dir():
        print(f"no serena memories dir at {SERENA_MEMORIES}")
        return 0
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    payload: dict[str, str] = {}
    digests: dict[str, str] = {}
    for mem in sorted(SERENA_MEMORIES.glob("*.md")):
        body = mem.read_text(encoding="utf-8", errors="replace")
        digest = hashlib.sha256(body.encode()).hexdigest()
        digests[mem.name] = digest
        if state.get(mem.name) != digest:
            payload[mem.stem] = body[:7000]
    if not payload:
        print("synced=0 skipped=all failed=0")
        return 0
    blob = base64.b64encode(json.dumps(payload).encode()).decode()
    proc = subprocess.run(
        ["docker", "exec", "-i", CONTAINER, "python3", "-c", REMOTE_SNIPPET],
        input=blob.encode(),
        capture_output=True,
        timeout=120,
    )
    out = proc.stdout.decode(errors="replace").strip().splitlines()
    if proc.returncode != 0 or not out:
        print(f"bridge failed: {proc.stderr.decode(errors='replace')[:300]}", file=sys.stderr)
        return 1
    try:
        results = json.loads(out[-1])
    except Exception:
        print(f"unexpected bridge output: {out[-1][:200]}", file=sys.stderr)
        return 1
    failed = 0
    synced = 0
    for key, ok in results:
        if ok:
            state[f"{key}.md"] = digests.get(f"{key}.md", "")
            synced += 1
        else:
            failed += 1
    STATE.write_text(json.dumps(state, indent=1))
    print(f"synced={synced} skipped={len(digests) - len(payload)} failed={failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(sync())
