"""Celery task — write the daily company-brain journal (memory + NC note)."""

import logging
from datetime import date

from celery import shared_task
from sqlalchemy import exists, select

from app.models.social_account import SocialAccount
from app.models.user import Team
from app.services import company_brain
from app.worker._async import get_session_factory, run_async

celery_app = __import__("app.worker.celery_app", fromlist=["celery_app"]).celery_app

celery_app.set_default()
celery_app.set_current()

logger = logging.getLogger(__name__)


async def _run(day: date | None = None) -> dict:
    async with get_session_factory()() as db:
        # Only teams with at least one connected social account produce
        # real signals — the hundreds of E2E/CI throwaway teams used to
        # race each other over the single shared note and the unordered
        # last writer won, usually an empty journal.
        teams = (await db.execute(select(Team).where(exists().where(SocialAccount.team_id == Team.id)).order_by(Team.name))).scalars().all()
        result = await company_brain.write_daily_journal(db, teams, day=day)
    logger.info(
        "company brain journal %s: %d team(s) journaled, note=%s",
        result["day"],
        len(result["teams"]),
        result["note"],
    )
    return {"teams": len(result["teams"]), "note": result["note"], "journals": result["teams"]}


@shared_task
def write_company_brain_journal(day: str | None = None) -> dict | None:
    """Nightly: persist the day's real outcomes into the team brain.

    ``day`` is an optional ISO date (YYYY-MM-DD) for safe reruns/backfills —
    the Nextcloud note title is per-day, so a rerun updates the same note
    instead of duplicating it.
    """
    if not company_brain.company_brain_enabled():
        return None
    try:
        journal_day = date.fromisoformat(day) if day else None
        return run_async(_run(journal_day))
    except Exception as exc:
        logger.warning("company brain journal failed: %s", exc)
        return None
