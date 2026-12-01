#!/usr/bin/env python3
"""One-off funnel_state backfill — populate funnel_persons + today's snapshot.

Phase-0 bootstrap for the funnel projection. Pulls EspoCRM + Postgres funnel
signals and upserts ``funnel_persons`` (idempotent — safe to re-run).

Run inside social-api (PYTHONPATH=/app) or the backend venv:

    python scripts/funnel_state_backfill.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def main() -> None:
    from app.services import funnel_state

    result = await funnel_state.rebuild()
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    asyncio.run(main())
