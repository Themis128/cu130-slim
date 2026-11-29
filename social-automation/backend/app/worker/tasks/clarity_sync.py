"""clarity-sync — pull Microsoft Clarity live-insights into ``analytics_events``.

Runs 3min before export-datalake so the fresh ``clarity_insights`` events
land in the lake on the same export pass (paired with swetrix-sync at :08).
"""

from __future__ import annotations

from celery import shared_task

from app.services import clarity_sync
from app.worker._async import run_async, task_session
from app.worker.celery_app import celery_app

celery_app.set_default()
celery_app.set_current()


@shared_task(name="app.worker.tasks.clarity_sync.sync_clarity")
def sync_clarity() -> dict:
    """Sweep every Clarity dimension into ``clarity_insights`` events."""

    async def _run() -> dict:
        async with task_session() as db:
            return await clarity_sync.sync_clarity(db)

    return run_async(_run())
