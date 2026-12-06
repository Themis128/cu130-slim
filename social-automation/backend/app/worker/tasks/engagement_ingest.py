"""Feed ingestion — pull fresh posts from followed accounts → candidates.

X: reverse-chronological timeline via REST v2 (API-clean path first).
"""

import datetime
import logging

import httpx
from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(name="app.worker.tasks.engagement_ingest.ingest_x_feed", bind=True)
def ingest_x_feed(self):
    from app.worker._async import run_async
    from app.worker.tasks._ingest_artifact import record_ingest_artifact

    result = run_async(_x())
    run_async(record_ingest_artifact("ingest-x-feed", result or {}))
    return result


async def _x():
    from sqlalchemy import select

    from app.models.engagement import EngagementCandidate
    from app.models.social_account import SocialAccount
    from app.worker._async import task_session

    async with task_session() as db:
        acct = (await db.execute(select(SocialAccount).where(SocialAccount.platform == "twitter", SocialAccount.status == "active"))).scalars().first()
        if not acct:
            return {"error": "no active twitter account"}
        from app.core.security import decrypt_token

        token = decrypt_token(acct.access_token_enc)
        if not token:
            return {"error": "empty token"}
        from app.services.engagement_actors.x_actor import resolve_user_id

        uid = await resolve_user_id(acct, token)
        if not uid:
            return {"error": "no x user id — set meta_data.user_id or a numeric account_id"}
        # Persist the resolved user_id before any early return below —
        # it was missing from meta_data, which is why /users/None/* used
        # to go out and this task never ingested a post.
        await db.commit()
        async with httpx.AsyncClient(timeout=20) as h:
            r = await h.get(
                f"https://api.twitter.com/2/users/{uid}/timelines/reverse_chronological",
                headers={"Authorization": f"Bearer {token}"},
                params={"max_results": 20, "tweet.fields": "author_id,text,created_at"},
            )
            if r.status_code in (401, 403):
                # Token lacks timeline scope or the account is suspended —
                # record on the account so the silent stall is visible,
                # instead of crashing the job.
                msg = f"x timeline {r.status_code} (token lacks access — re-auth needed)"
                logger.warning("[x-ingest] %s", msg)
                acct.meta_data = {**(acct.meta_data or {}), "last_error": msg}
                await db.commit()
                return {"error": msg}
            if r.status_code != 200:
                return {"error": f"x timeline {r.status_code}"}
            tweets = r.json().get("data", [])
        new = 0
        for t in tweets:
            exists = (await db.execute(select(EngagementCandidate).where(EngagementCandidate.post_id == t["id"]))).scalars().first()
            if exists:
                continue
            db.add(
                EngagementCandidate(
                    platform="twitter",
                    author_handle=t.get("author_id", ""),
                    post_id=t["id"],
                    post_text=t.get("text", ""),
                    posted_at=datetime.datetime.fromisoformat(t["created_at"].replace("Z", "+00:00")),
                )
            )
            new += 1
        await db.commit()
        return {"new_candidates": new}
