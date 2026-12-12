"""Meta community-management beat — IG + FB Page comment moderation.

Mirrors ``app.worker.tasks.linkedin_community`` for the Meta platforms.
Every ``SOCIAL_COMMUNITY_INTERVAL_H`` hours (RotatingPhaseSchedule) the task:

1. Pulls top-level comments on each active Instagram business account's and
   the Facebook Page's recent posts (``social_community`` service).
2. Dedupes against ``analytics_events`` (``platform_event_id`` = the comment
   id, ``event_type`` = ``ig_community_comment`` / ``fb_community_comment``)
   so each comment is processed once.
3. Classifies each new comment (``linkedin_community.classify_comment``):
   - ``spam`` → ``hide_comment`` — itself gated by ``IG_COMMENT_HIDE`` /
     ``FB_COMMENT_HIDE`` (default off → alert so a human decides).
   - ``lead`` / ``question`` → alerts the ops lane. Gated
     ``pending_human_gate`` reply seeding is opt-in
     (``SOCIAL_COMMUNITY_SEED_REPLIES=1``) because the full-auto
     ``comment_autoreply`` lane owns public replies; when enabled, the
     dispatch beat drafts the reply, serena_review/preflight gate it, and
     ``ig_actor`` / ``fb_actor`` post it through the Graph API.
   - ``praise`` / ``other`` → journaled only.
4. Alerts Telegram #ops with the per-run digest (same lane as LinkedIn).
"""

import logging
import os
from datetime import UTC, datetime
from typing import Any

from celery import shared_task
from sqlalchemy import select

from app.models.analytics import AnalyticsEvent
from app.services import social_community
from app.services.linkedin_community import classify_comment
from app.worker._async import run_async, task_session

logger = logging.getLogger(__name__)

MAX_POSTS = int(os.getenv("SOCIAL_COMMUNITY_MAX_POSTS", "10"))
MAX_AGE_H = float(os.getenv("SOCIAL_COMMUNITY_MAX_AGE_H", "168"))
IG_HIDE = os.getenv("IG_COMMENT_HIDE", "0") == "1"
FB_HIDE = os.getenv("FB_COMMENT_HIDE", "0") == "1"
# ``comment_autoreply`` is the canonical full-auto reply lane on FB/IG.
# Keep the moderation lane's older human-gate reply seeding opt-in so the
# two lanes cannot double-answer a comment when their sweep times overlap.
SEED_REPLIES = os.getenv("SOCIAL_COMMUNITY_SEED_REPLIES", "0") == "1"


@shared_task(
    name="app.worker.tasks.social_community.moderate_social_community",
    bind=True,
    max_retries=0,
)
def moderate_social_community(self):
    return run_async(_run())


async def _already_seen(db, team_id, event_type: str, comment_id: str) -> bool:
    row = (
        await db.execute(
            select(AnalyticsEvent.id)
            .where(
                AnalyticsEvent.event_type == event_type,
                AnalyticsEvent.platform_event_id == comment_id,
                AnalyticsEvent.team_id == team_id,
            )
            .limit(1)
        )
    ).first()
    return row is not None


async def _seed_reply(db, team_id, platform: str, comment: dict, bucket: str) -> bool:
    """Queue a gated reply draft for a buying-signal comment — same contract
    as ``linkedin_community._seed_reply``: an ``EngagementCandidate`` keyed by
    the post id plus a ``pending_human_gate`` comment action carrying
    ``reply_to_comment`` / ``commenter_text``. ``social_account_id`` in
    meta_data pins the reply to the account that owns the media, so the
    actor posts as the right identity.
    """
    from app.models.engagement import EngagementAction, EngagementCandidate

    post_id, cid = comment.get("post_id"), comment.get("comment_id")
    if not post_id or not cid:
        return False
    exists = (
        await db.execute(
            select(EngagementAction.id)
            .where(
                EngagementAction.platform == platform,
                EngagementAction.meta_data["reply_to_comment"].astext == cid,
            )
            .limit(1)
        )
    ).first()
    if exists:
        return False
    # Reverse half of the dedupe contract: if the full-auto lane already
    # saw this comment first, do not park a second human-gated reply.
    from app.services import comment_autoreply

    if await comment_autoreply.already_processed(db, team_id, platform, cid):
        return False
    cand = (await db.execute(select(EngagementCandidate).where(EngagementCandidate.post_id == post_id))).scalars().first()
    if not cand:
        db.add(
            EngagementCandidate(
                platform=platform,
                author_handle=(comment.get("account_user") or platform)[:120],
                author_name=(comment.get("account_user") or platform)[:120],
                post_id=post_id,
                post_text=(comment.get("text") or "")[:400],
                posted_at=datetime.now(UTC),
                connection_tier="high",
                scored=True,
                meta_data={"source": "community_reply"},
            )
        )
    db.add(
        EngagementAction(
            platform=platform,
            target_post_id=post_id,
            target_author=(comment.get("actor") or "commenter")[:120],
            action="comment",
            score=9.5,
            status="pending_human_gate",
            meta_data={
                "reply_to_comment": cid,
                "commenter_text": (comment.get("text") or "")[:300],
                "comment_bucket": bucket,
                "social_account_id": comment.get("social_account_id"),
                "post_permalink": comment.get("post_permalink"),
                "source": "community_reply",
            },
        )
    )
    return True


async def _record(db, team_id, comment: dict, platform: str, event_type: str, bucket: str, action: str) -> None:
    import uuid

    acct_id = comment.get("social_account_id")
    db.add(
        AnalyticsEvent(
            team_id=team_id,
            social_account_id=uuid.UUID(acct_id) if acct_id else None,
            event_type=event_type,
            platform=platform,
            platform_event_id=comment["comment_id"],
            occurred_at=datetime.now(UTC),
            meta_data={
                "bucket": bucket,
                "action": action,
                "post_id": comment.get("post_id"),
                "actor": comment.get("actor"),
                "text": (comment.get("text") or "")[:300],
            },
        )
    )


async def _moderate(db, platform: str, comments: list[dict[str, Any]], stats: dict, alerts: list[str]) -> None:
    event_type = ("ig" if platform == "instagram" else "fb") + "_community_comment"
    hide_enabled = IG_HIDE if platform == "instagram" else FB_HIDE

    import uuid

    account_ids = {uuid.UUID(str(c["social_account_id"])) for c in comments if c.get("social_account_id")}
    team_id = None
    if account_ids:
        from app.models.social_account import SocialAccount

        acc = (
            (
                await db.execute(
                    select(SocialAccount).where(SocialAccount.id.in_(account_ids))
                )
            )
            .scalars()
            .first()
        )
        team_id = acc.team_id if acc else None
    if team_id is None:
        return

    for c in comments:
        cid = c.get("comment_id")
        if not cid or await _already_seen(db, team_id, event_type, cid):
            stats["dedup"] += 1
            continue
        bucket = classify_comment(c.get("text") or "")
        action = "journal"
        if bucket == "spam":
            stats["spam"] += 1
            if hide_enabled:
                try:
                    import uuid

                    from app.core.security import decrypt_token
                    from app.models.social_account import SocialAccount

                    acc = (
                        await db.execute(
                            select(SocialAccount).where(SocialAccount.id == uuid.UUID(str(c.get("social_account_id"))))
                        )
                    ).scalars().first()
                    if platform == "instagram":
                        await social_community._ig_client(acc).hide_comment(cid, hide=True)
                    else:
                        from app.services.facebook_api import FacebookAPIClient

                        await FacebookAPIClient(access_token=decrypt_token(acc.access_token_enc), page_id=acc.account_id).hide_comment(cid)
                    stats["hidden"] += 1
                    action = "hidden"
                except Exception as exc:  # noqa: BLE001
                    stats["errors"].append(f"hide {cid}: {type(exc).__name__}")
                    action = "hide_failed"
            else:
                stats["hide_dry_run"] += 1
                action = "hide_dry_run"
                alerts.append(f"{platform} spam (hide disabled): {(c.get('text') or '')[:120]}")
        elif bucket in ("lead", "question"):
            stats["leads" if bucket == "lead" else "questions"] += 1
            if SEED_REPLIES:
                if await _seed_reply(db, team_id, platform, c, bucket):
                    stats["reply_seeded"] += 1
                    action = "reply_seeded"
                else:
                    action = "reply_deduped"
            else:
                action = "reply_autoreply_lane"
            alerts.append(f"{platform} {bucket} @{c.get('actor')}: {(c.get('text') or '')[:140]}")
        await _record(db, team_id, c, platform, event_type, bucket, action)


async def _run() -> dict[str, Any]:
    stats: dict[str, Any] = {
        "comments": 0,
        "ig": {"comments": 0, "errors": []},
        "fb": {"comments": 0, "errors": []},
        "spam": 0,
        "hidden": 0,
        "hide_dry_run": 0,
        "leads": 0,
        "questions": 0,
        "reply_seeded": 0,
        "dedup": 0,
        "errors": [],
    }
    alerts: list[str] = []

    async with task_session() as db:
        ig = await social_community.ig_post_comments(db, max_media=MAX_POSTS, max_age_h=MAX_AGE_H)
        fb = await social_community.fb_post_comments(db, max_posts=MAX_POSTS, max_age_h=MAX_AGE_H)
        stats["ig"]["comments"] = len(ig.get("comments") or [])
        stats["ig"]["errors"] = ig.get("errors") or []
        stats["fb"]["comments"] = len(fb.get("comments") or [])
        stats["fb"]["errors"] = fb.get("errors") or []
        stats["comments"] = stats["ig"]["comments"] + stats["fb"]["comments"]

        await _moderate(db, "instagram", ig.get("comments") or [], stats, alerts)
        await _moderate(db, "facebook", fb.get("comments") or [], stats, alerts)
        await db.commit()

    if alerts:
        from app.services.slack_notifications import send_telegram_alert

        body = "\n".join(f"• {a}" for a in alerts[:10])
        await send_telegram_alert(
            "ops",
            f"Meta community: {stats['leads']} lead(s), {stats['questions']} question(s), "
            f"{stats['spam']} spam on IG/FB comments "
            f"({stats['reply_seeded']} reply drafts seeded)\n{body}",
        )
    logger.info("social-community: %s", stats)
    return stats
