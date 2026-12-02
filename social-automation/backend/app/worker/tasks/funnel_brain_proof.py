"""Read-only proof watcher for the daily funnel-brain sweep.

The brain itself alerts when it runs and something fails, but a missed beat is
silent. This watcher runs after the sweep margin, checks only the decision
artifact, writes its own audit artifact, and escalates silence to ops. It
never re-queues the brain: dispatch can send real nurture mail.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select

from app.models.funnel_state import FunnelDecision
from app.models.user import AuditLog, Team
from app.worker._async import run_async, task_session
from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)


def _status_value(value: Any) -> str:
    return str(getattr(value, "value", value))


async def _proof_counts(db: Any, today: Any) -> dict[str, Any]:
    rows = (
        await db.execute(
            select(FunnelDecision.status, func.count())
            .where(FunnelDecision.sweep_day == today)
            .group_by(FunnelDecision.status)
        )
    ).all()
    by_status = {_status_value(status): int(count) for status, count in rows}
    total = sum(by_status.values())
    failed = by_status.get("failed", 0)
    if total == 0:
        verdict = "missing"
    elif failed == total:
        verdict = "failed"
    else:
        verdict = "ok"
    return {
        "date": today.isoformat(),
        "verdict": verdict,
        "total": total,
        "failed": failed,
        "proposed": by_status.get("proposed", 0),
        "done": by_status.get("done", 0),
        "dispatched": by_status.get("dispatched", 0),
        "by_status": by_status,
    }


async def _write_artifact(db: Any, result: dict[str, Any]) -> None:
    try:
        team = (await db.execute(select(Team).limit(1))).scalars().first()
        if team is not None:
            db.add(
                AuditLog(
                    team_id=team.id,
                    action="funnel-brain-proof-watch",
                    resource_type="sweep",
                    detail=f"date={result['date']} verdict={result['verdict']} total={result['total']} failed={result['failed']}",
                    meta={k: result[k] for k in ("date", "verdict", "total", "failed", "proposed", "done", "dispatched", "by_status")},
                )
            )
        await db.commit()
    except Exception:  # noqa: BLE001 — proof alerting must not kill the watcher
        logger.exception("funnel-brain proof artifact write failed")


async def _alert_missing(result: dict[str, Any]) -> bool:
    try:
        from app.services.slack_notifications import send_telegram_alert

        return await send_telegram_alert(
            "ops",
            "Funnel brain proof missing: no usable funnel_decisions rows for "
            f"{result['date']} after the 06:45 Athens sweep margin "
            f"(verdict={result['verdict']}, total={result['total']}, failed={result['failed']}). "
            "This watcher is read-only and did not rerun the brain because dispatch can send real mail. "
            "Check funnel-brain-ops/funnel-proof-ops before acting.",
        )
    except Exception:  # noqa: BLE001
        logger.exception("funnel-brain proof alert failed")
        return False


async def _run() -> dict[str, Any]:
    today = datetime.now(UTC).date()
    async with task_session() as db:
        result = await _proof_counts(db, today)
        await _write_artifact(db, result)
    alerted = False
    if result["verdict"] != "ok":
        alerted = await _alert_missing(result)
    return {**result, "alerted": alerted}


@celery_app.task(name="app.worker.tasks.funnel_brain_proof.run_funnel_brain_proof_watch")
def run_funnel_brain_proof_watch() -> dict[str, Any]:
    """Daily 07:20 Athens: prove the 06:45 funnel brain left decision artifacts."""
    return run_async(_run())
