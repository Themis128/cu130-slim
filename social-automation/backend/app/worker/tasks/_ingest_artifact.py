"""Workforce-audit artifact writer for engagement-ingest lanes.

Each ingest task calls ``record_ingest_artifact(name, result)`` at the end of
a run — success, zero-new, or a clean skip — so the workforce audit sees a
clock-in even on quiet lanes. Task exceptions never reach here, which keeps
"dark" meaningful: the worker literally did not run.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


async def record_ingest_artifact(action: str, result: dict[str, Any]) -> None:
    try:
        from sqlalchemy import select

        from app.models.user import AuditLog, Team
        from app.worker._async import get_session_factory

        session_factory = get_session_factory()
        async with session_factory() as db:
            team = (await db.execute(select(Team).limit(1))).scalars().first()
            if team is None:
                return
            detail = " ".join(f"{k}={v}" for k, v in result.items() if not isinstance(v, (dict, list)))[:900]
            db.add(
                AuditLog(
                    team_id=team.id,
                    action=action,
                    resource_type="sweep",
                    detail=detail,
                    meta=result if isinstance(result, dict) else {"result": result},
                )
            )
            await db.commit()
    except Exception:  # noqa: BLE001 — artifact write must never fail the ingest
        logger.exception("ingest artifact write failed for %s", action)
