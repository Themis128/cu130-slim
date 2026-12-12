"""Celery analytics sync — pull LinkedIn (etc.) post metrics into Postgres."""

import os

from celery import shared_task
from sqlalchemy import select

from app.models.user import Team
from app.services.analytics_sync import sync_team_analytics
from app.worker._async import run_async, task_session
from app.worker.celery_app import celery_app

celery_app.set_default()
celery_app.set_current()


_worker_db = task_session


def _default_sync_days() -> int:
    """Rolling re-sync lookback for the frequent beat.

    Social-platform post metrics mostly mutate for recent posts; re-scanning
    a full year every 30 minutes made this one task occupy a default-worker
    slot for many minutes (2026-12-12 comment-autoreply starvation). The
    frequent beat is therefore incremental-by-window, while a separate daily
    deep beat passes ANALYTICS_SYNC_DEEP_DAYS for late-arriving corrections.
    """
    return max(1, int(os.getenv("ANALYTICS_SYNC_DAYS", "30")))


@shared_task
def sync_all_analytics(days: int | None = None) -> dict:
    """Fetch platform analytics for every team and store snapshots in Postgres.

    Analytics tables (analytics_events, post_analytics_snapshots) are
    Postgres-primary — they are NOT synced to D1 to stay within the free
    tier write limit (100K rows/day).
    """
    return run_async(_sync_all_analytics_async(days=days))


async def _sync_all_analytics_async(days: int | None = None) -> dict:
    from typing import Any

    lookback_days = days or _default_sync_days()
    summary: dict[str, Any] = {"teams": 0, "synced": 0, "errors": [], "days": lookback_days}
    async with _worker_db() as db:
        teams = (await db.execute(select(Team))).scalars().all()
        for team in teams:
            summary["teams"] += 1
            try:
                result = await sync_team_analytics(db, team.id, days=lookback_days)
                summary["synced"] += result.synced
                summary["errors"].extend(result.errors[:20])
            except Exception as exc:  # noqa: BLE001
                await db.rollback()
                summary["errors"].append(f"team {team.id}: {exc}")
    return summary


@shared_task
def sync_team_analytics_task(team_id: str, days: int = 365) -> dict:
    """Fetch analytics for a single team. Postgres-primary (no D1 sync)."""
    return run_async(_sync_team_async(team_id, days))


async def _sync_team_async(team_id: str, days: int) -> dict:
    import uuid

    async with _worker_db() as db:
        result = await sync_team_analytics(db, uuid.UUID(team_id), days=days)
        return {
            "synced": result.synced,
            "skipped": result.skipped,
            "errors": result.errors,
            "snapshots": result.snapshots[:50],
        }
