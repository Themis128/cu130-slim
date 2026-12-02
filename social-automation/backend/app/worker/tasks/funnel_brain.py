"""funnel-brain — daily funnel decision sweep (Phase 5: score + measure/learn).

Collects funnel_persons stage counts, score tiers + actionable cohorts,
runs the pure decide() rule engine, dispatches reversible kinds through
existing gated executors (nurture_sweep, email_suppressions, mautic_sync),
writes funnel_decisions rows and journals the plan to company_brain.
Human-gate and escalate decisions stay proposed until the Phase 4 approval
lane. Set FUNNEL_BRAIN_DISPATCH_ENABLED=false for observe mode.
"""

from __future__ import annotations

import logging

from sqlalchemy import select

from app.models.user import Team
from app.services.funnel_brain import run_for_team
from app.worker._async import run_async, task_session
from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="app.worker.tasks.funnel_brain.run_funnel_brain")
def run_funnel_brain() -> dict:
    """Daily: funnel snapshot → decide → dispatch (reversible) → journal → log, per team."""
    return run_async(_run())


async def _run() -> dict:
    results: list[dict] = []
    async with task_session() as db:
        teams = (await db.execute(select(Team))).scalars().all()
        for team in teams:
            try:
                results.append(await run_for_team(db, team))
            except Exception as exc:  # noqa: BLE001 — one team must not kill the sweep
                logger.warning("funnel_brain failed for team %s: %s", team.id, str(exc)[:200])
                results.append({"team_id": str(team.id), "status": "failed", "reason": str(exc)[:160]})
        await db.commit()
    return {"teams": len(results), "results": results}
