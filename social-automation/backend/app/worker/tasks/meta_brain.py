"""meta-brain — 30-minute supervisor sweep over the funnel/channel brains.

Watches the domains the sub-brains depend on (projection freshness, lane
activity, watcher registry, publish pipeline, account health), auto-requeues
idempotent monitor tasks when they starve, escalates everything human-shaped
to Telegram #ops, and journals each sweep to company_brain. Never raises
lane paces, never bypasses approval gates, never dispatches irreversible
actions — it is a supervisor, not a second driver.
"""

from __future__ import annotations

import logging

from sqlalchemy import select

from app.models.user import Team
from app.services.meta_brain import run_for_team
from app.worker._async import run_async, task_session
from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="app.worker.tasks.meta_brain.run_meta_brain")
def run_meta_brain() -> dict:
    """Every 30min: cross-domain sense → analyze → bounded act → journal, per team."""
    return run_async(_run())


async def _run() -> dict:
    results: list[dict] = []
    async with task_session() as db:
        teams = (await db.execute(select(Team))).scalars().all()
        for team in teams:
            try:
                results.append(await run_for_team(db, team))
            except Exception as exc:  # noqa: BLE001 — one team must not kill the sweep
                logger.warning("meta_brain failed for team %s: %s", team.id, str(exc)[:200])
                results.append({"team_id": str(team.id), "status": "failed", "reason": str(exc)[:160]})
        await db.commit()
    return {"teams": len(results), "results": results}
