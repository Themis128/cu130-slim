"""Celery task: daily datalake digest → Nextcloud Talk ops room.

Owner directive 2026-12-09 — datalake insights surface into Talk rooms;
the ops room carries the scheduled report digest where the owner reads it.
"""

from __future__ import annotations

from typing import Any

from celery import shared_task

from app.worker._async import run_async, task_session


@shared_task(name="app.worker.tasks.talk_digest.send_talk_datalake_digest")
def send_talk_datalake_digest() -> dict[str, Any]:
    """Render + post the datalake digest into the Talk ops room, per team."""
    return run_async(_run())


async def _run() -> dict[str, Any]:
    from app.services.talk_digest import run_talk_digest_for_all_teams

    async with task_session() as db:
        results = await run_talk_digest_for_all_teams(db)
    return {
        "teams": len(results),
        "posted": sum(1 for r in results if r.get("posted")),
        "results": results,
    }
