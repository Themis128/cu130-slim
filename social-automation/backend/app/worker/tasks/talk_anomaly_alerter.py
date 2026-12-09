"""Celery task: real-time anomaly alerter → Nextcloud Talk alerts room.

30-minute cadence — interrupts where the daily digest only reports.
"""

from __future__ import annotations

from typing import Any

from celery import shared_task

from app.worker._async import run_async, task_session


@shared_task(name="app.worker.tasks.talk_anomaly_alerter.run_talk_anomaly_alerts")
def run_talk_anomaly_alerts() -> dict[str, Any]:
    """Detect + post fresh anomalies into the Talk alerts room."""
    return run_async(_run())


async def _run() -> dict[str, Any]:
    from app.services.talk_anomaly_alerter import run_anomaly_alert_check

    async with task_session() as db:
        return await run_anomaly_alert_check(db)
