"""meta-ops-orchestrator Celery task — drains the Meta-brain inbox.

Runs every 15 minutes on the ``meta`` queue. Pops JSON tasks enqueued via
``scripts/meta_ops_task.py`` (or the service ``enqueue()``), dispatches to
the whitelisted handler registry in ``app.services.meta_ops_orchestrator``,
journals outcomes to the company brain and alerts failures to Telegram.
"""

import logging
import time

from app.worker._async import run_async, task_session
from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="app.worker.tasks.meta_ops_orchestrator.drain_meta_ops_inbox", bind=True, max_retries=1)
def drain_meta_ops_inbox(self):
    async def _run():
        from app.services.meta_ops_orchestrator import drain

        async with task_session() as db:
            return await drain(db)

    async def _heartbeat():
        from app.services.meta_ops_orchestrator import LAST_DRAIN_KEY, _redis

        r = await _redis()
        try:
            await r.set(LAST_DRAIN_KEY, str(int(time.time())))
        finally:
            await r.aclose()

    try:
        stats = run_async(_run())
        logger.info("meta-ops drain: %s", stats)
        try:
            run_async(_heartbeat())
        except Exception:
            logger.warning("meta-ops heartbeat write failed", exc_info=True)
        return stats
    except Exception as exc:
        logger.exception("meta-ops drain failed")
        raise self.retry(exc=exc, countdown=120)
