"""Reciprocity loop — recompute candidate tiers from real outcomes.

Tiers feed score_candidate()'s RYR weighting:
  high   = author is in EspoCRM (lead/contact) OR engaged back >=2x
  medium = is a connection/followed
  low    = cold
Runs daily; reads engagement_actions (outbound) + espocrm lead handles.
"""

import logging

from celery import shared_task
from sqlalchemy import func, select

logger = logging.getLogger(__name__)


@shared_task(name="app.worker.tasks.engagement_tiers.update_connection_tiers", bind=True, max_retries=1)
def update_connection_tiers(self):
    from app.worker._async import run_async

    return run_async(_run())


async def _run():
    from app.models.engagement import EngagementAction, EngagementCandidate
    from app.worker._async import task_session

    async with task_session() as db:
        # outbound volume per author — authors we've engaged get reciprocity credit
        vol: dict[str, int] = {
            str(author): int(cnt)
            for author, cnt in (
                await db.execute(
                    select(EngagementAction.target_author, func.count()).where(EngagementAction.status == "acted").group_by(EngagementAction.target_author)
                )
            ).all()
        }

        # inbound reciprocity — authors who commented on OUR posts (reply
        # rows seeded by linkedin_community carry commenter_text). They
        # engaged back, which is worth more than anything we send.
        replied = {
            str(author)
            for (author,) in (
                await db.execute(
                    select(EngagementAction.target_author).where(
                        func.coalesce(EngagementAction.meta_data["commenter_text"].astext, "") != ""
                    )
                )
            ).all()
            if author
        }

        cands = (await db.execute(select(EngagementCandidate))).scalars().all()
        bumped = {"high": 0, "medium": 0, "low": 0}
        for c in cands:
            engaged = vol.get(c.author_handle, 0)
            if c.in_crm or engaged >= 2 or c.author_handle in replied:
                tier = "high"
            elif c.is_connection or c.is_followed:
                tier = "medium"
            else:
                tier = "low"
            if c.connection_tier != tier:
                c.connection_tier = tier
                bumped[tier] += 1

        # stamp engaged_back on the prospect registry so the warm-invite
        # lane and reports can see who reciprocated
        from app.models.engagement import LinkedinProspect
        from app.services.engagement import prospect_handle

        back = 0
        for handle in replied:
            h = prospect_handle(handle)
            if not h:
                continue
            row = (await db.execute(select(LinkedinProspect).where(LinkedinProspect.handle == h))).scalars().first()
            if row and not (row.signals or {}).get("engaged_back"):
                sig = dict(row.signals or {})
                sig["engaged_back"] = True
                row.signals = sig
                back += 1
        if back:
            logger.info("[tiers] %d prospects marked engaged_back", back)
        await db.commit()
        logger.info("[tiers] %s", bumped)
        return bumped
