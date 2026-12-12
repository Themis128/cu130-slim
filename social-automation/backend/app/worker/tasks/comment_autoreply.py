"""Comment-autoreply sweep — full-auto inbound comment replies (owner directive 2026-12-12).

Every ``COMMENT_AUTOREPLY_INTERVAL_MIN`` (default 30m):

1. For each enabled platform (linkedin/facebook/instagram), pull comments on
   our recent posts through the official APIs.
2. Dedupe against ``analytics_events`` (``comment_autoreply`` /
   ``comment:{platform}:{id}``) — each comment is processed exactly once, ever.
3. Classify (``comment_autoreply.classify_inbound``):
   - spam/abuse → recorded, silently ignored.
   - escalate (legal/refund/fraud) → P2 Telegram, no public reply.
   - question/praise/other/pricing → DMR-drafted reply, posted through the
     platform API after quality + groundedness + style gates. Any gate
     failure means NO reply — silence beats a bad public answer.
4. Human pacing: caps per run/hour plus jittered delays between posts.

LinkedIn coordination: the legacy ``linkedin_community`` moderation lane keeps
its spam-hide role but its human-gate reply seeding defers to this lane when
``COMMENT_AUTOREPLY_ENABLED`` (patched there). Comments already seeded into
the human-gate pipeline BEFORE this lane existed are skipped here — they stay
owned by the approval queue so nobody ever gets two public replies.
"""

import logging
import os
from typing import Any

from celery import shared_task
from sqlalchemy import select

from app.services import comment_autoreply as car
from app.worker._async import run_async, task_session

logger = logging.getLogger(__name__)

INTERVAL_MIN = int(os.getenv("COMMENT_AUTOREPLY_INTERVAL_MIN", "30"))


@shared_task(
    name="app.worker.tasks.comment_autoreply.comment_autoreply_sweep",
    bind=True,
    max_retries=0,
)
def comment_autoreply_sweep(self):
    return run_async(_run())


async def _resolve_teams(db) -> list:
    """Distinct team ids across active linkedin/facebook/instagram accounts."""
    from app.models.social_account import SocialAccount

    rows = (
        (
            await db.execute(
                select(SocialAccount.team_id)
                .where(
                    SocialAccount.platform.in_(["linkedin", "facebook", "instagram"]),
                    SocialAccount.status == "active",
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


async def _seeded_in_human_gate(db, comment_urn: str) -> bool:
    """True when a gated lane already parked this comment in the
    human-approval pipeline — those stay owned by the queue (no double reply).
    Covers the LinkedIn community lane (comment URN) and the Meta community
    moderation lane (Graph comment id in ``meta_data.reply_to_comment``).
    """
    if not comment_urn:
        return False
    from app.models.engagement import EngagementAction

    row = (
        await db.execute(
            select(EngagementAction.id)
            .where(EngagementAction.meta_data["reply_to_comment"].astext == comment_urn)
            .limit(1)
        )
    ).first()
    return row is not None


async def _process_platform(db, team_id, platform: str, stats: dict[str, Any]) -> None:
    fetcher = car.FETCHERS.get(platform)
    replier = car.REPLIERS.get(platform)
    if not fetcher or not replier:
        return
    try:
        comments = await fetcher(db, team_id)
    except Exception as exc:
        logger.warning("autoreply %s fetch failed: %r", platform, exc)
        stats["errors"].append(f"{platform}-fetch: {exc!r}")
        return
    stats["scanned"][platform] = len(comments)

    # LinkedIn grounding needs post text — org_post_comments doesn't carry it.
    post_texts: dict[str, str] = {}
    if platform == "linkedin" and comments:
        try:
            from app.services import linkedin_feed

            ctx = await linkedin_feed.org_ctx()
            if ctx:
                _t, actor = ctx
                posts = await linkedin_feed.list_posts(actor, count=car.scan_post_count())
                for p in posts.get("posts") or []:
                    urn = p.get("id") or p.get("urn") or ""
                    commentary = p.get("commentary")
                    if isinstance(commentary, dict):
                        txt = commentary.get("text") or ""
                    else:
                        txt = commentary or p.get("text") or ""
                    if urn:
                        post_texts[str(urn)] = txt
        except Exception as exc:
            logger.info("autoreply linkedin post-text map failed: %r", exc)

    for c in comments:
        if stats["replied"] >= car.max_per_run():
            stats["deferred"] += 1
            continue
        cid = c.get("comment_id") or ""
        if not cid:
            continue
        if await car.already_processed(db, team_id, platform, cid):
            continue

        text = (c.get("text") or "").strip()
        author = c.get("author") or ""
        bucket = car.classify_inbound(text)

        if bucket in car.SILENT_BUCKETS:
            await car.record_event(db, team_id, platform, cid, f"skipped-{bucket}", {"author": author, "text": text[:200]})
            stats["skipped"] += 1
            continue

        if bucket in car.ALERT_BUCKETS:
            await car.record_event(db, team_id, platform, cid, "alerted", {"author": author, "text": text[:200]})
            await car.alert_escalation(platform, author, text, c.get("post_url") or "")
            stats["alerted"] += 1
            continue

        # Human-gate guard: never double-reply a comment a gated lane already
        # owns. LinkedIn community seeds by comment URN; the Meta community
        # moderation lane (#3622) seeds FB/IG by Graph comment id — same value
        # as ``cid`` here.
        gate_key = c.get("comment_urn") or cid
        if await _seeded_in_human_gate(db, gate_key):
            await car.record_event(db, team_id, platform, cid, "owned-by-gate-queue", {"author": author})
            stats["skipped"] += 1
            continue

        if await car.replies_last_hour(db, team_id) >= car.max_per_hour():
            stats["hourly-capped"] += 1
            # Do NOT record the event — next sweep retries within the cap.
            continue

        post_text = c.get("post_text") or post_texts.get(str(c.get("post_ref") or ""), "")
        draft, reason = await car.draft_reply(text, post_text, author or "there", platform, bucket)
        if not draft:
            await car.record_event(db, team_id, platform, cid, "draft-failed", {"reason": reason, "author": author})
            stats["draft_failed"] += 1
            continue

        try:
            result = await replier(c, draft)
        except Exception as exc:
            result = {"error": repr(exc)}
        if result.get("error"):
            await car.record_event(db, team_id, platform, cid, "post-failed", {"error": str(result["error"])[:300], "author": author})
            stats["post_failed"] += 1
            continue

        await car.record_event(
            db,
            team_id,
            platform,
            cid,
            "replied",
            {"author": author, "bucket": bucket, "reply": draft[:300], "comment": text[:200]},
        )
        stats["replied"] += 1
        logger.info("autoreply %s replied to %s (%s): %s", platform, author, bucket, draft[:80])
        await car.pacing_delay()


async def _run() -> dict[str, Any]:
    if not car.autoreply_enabled():
        return {"status": "disabled", "hint": "set COMMENT_AUTOREPLY_ENABLED=true"}

    stats: dict[str, Any] = {
        "status": "ok",
        "scanned": {},
        "replied": 0,
        "skipped": 0,
        "alerted": 0,
        "draft_failed": 0,
        "post_failed": 0,
        "deferred": 0,
        "hourly-capped": 0,
        "errors": [],
    }
    platforms = car.autoreply_platforms()
    async with task_session() as db:
        teams = await _resolve_teams(db)
        for team_id in teams:
            for platform in ("linkedin", "facebook", "instagram"):
                if platform not in platforms:
                    continue
                try:
                    await _process_platform(db, team_id, platform, stats)
                    await db.commit()
                except Exception as exc:
                    logger.exception("autoreply %s sweep failed", platform)
                    await db.rollback()
                    stats["errors"].append(f"{platform}: {exc!r}")
    stats["errors"] = stats["errors"][:5]
    return stats
