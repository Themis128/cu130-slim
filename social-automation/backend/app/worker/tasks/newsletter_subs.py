"""Celery task — weekly LinkedIn newsletter subscriber → CRM sync."""

import logging

from celery import shared_task

from app.worker._async import run_async

celery_app = __import__("app.worker.celery_app", fromlist=["celery_app"]).celery_app
celery_app.set_default()
celery_app.set_current()

logger = logging.getLogger(__name__)


async def _audit_row(result: dict | None) -> None:
    # Workforce-audit artifact — the sync lands in EspoCRM, not Postgres,
    # so without this row the beat reads "dark" forever.
    try:
        from sqlalchemy import select

        from app.models.user import AuditLog, Team
        from app.worker._async import get_session_factory

        session_factory = get_session_factory()
        async with session_factory() as db:
            team = (await db.execute(select(Team).limit(1))).scalars().first()
            if team is None:
                return
            db.add(
                AuditLog(
                    team_id=team.id,
                    action="newsletter-subs-sync",
                    resource_type="sweep",
                    detail=" ".join(f"{k}={v}" for k, v in (result or {}).items())[:900],
                    meta=result or {},
                )
            )
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("newsletter-subs artifact write failed")


async def _run() -> dict | None:
    from app.core.config import get_settings
    from app.services.newsletter_subscribers import sync_newsletter_subscribers

    urn = getattr(get_settings(), "LINKEDIN_NEWSLETTER_SERIES_URN", "")
    result = await sync_newsletter_subscribers(urn)
    await _audit_row(result)
    return result


@shared_task
def run_newsletter_subscriber_sync() -> dict | None:
    """Weekly — pull newsletter subscribers into EspoCRM via the sidecar."""
    try:
        return run_async(_run())
    except Exception as exc:  # noqa: BLE001
        logger.warning("newsletter subscriber sync failed: %s", exc)
        return None
