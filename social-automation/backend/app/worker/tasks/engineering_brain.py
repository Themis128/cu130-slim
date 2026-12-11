"""engineering-brain Celery task — the meta-orchestration sweep.

Runs on the default queue (cadence in celery_app.py, default */30min).
Reconciles resolved delegations, then packages automation-exhausted
incidents into agent-ready GitHub issues + Telegram alerts. Registered
in celery_app.py; governance contract in scripts/workforce_audit.py.
"""

import logging
from datetime import UTC, datetime

from app.worker._async import run_async, task_session
from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="app.worker.tasks.engineering_brain.engineering_brain_sweep", bind=True, max_retries=1)
def engineering_brain_sweep(self):
    async def _run():
        from app.services.engineering_brain import sweep

        async with task_session() as db:
            return await sweep(db)

    try:
        stats = run_async(_run())
        logger.info("engineering-brain sweep: %s", stats)
        # dead-man heartbeat — compose-watchdog + workforce audit read this;
        # a redis hiccup must not fail the sweep itself
        try:

            async def _heartbeat():
                import redis.asyncio as aioredis

                from app.core.config import get_settings

                r = aioredis.from_url(get_settings().REDIS_URL, decode_responses=True)
                try:
                    await r.set("engineering_brain:last_sweep", str(int(datetime.now(UTC).timestamp())))
                finally:
                    await r.aclose()

            run_async(_heartbeat())
        except Exception:
            logger.warning("engineering-brain heartbeat write failed", exc_info=True)
        return stats
    except Exception as exc:
        logger.exception("engineering-brain sweep failed")
        raise self.retry(exc=exc, countdown=120)
