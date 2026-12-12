"""Engagement sweep — score new candidates, draft 3C comments, dispatch
queued actions honoring jitter + caps."""

import logging
import os
import re
from datetime import UTC, datetime

import httpx
from celery import shared_task
from sqlalchemy import or_, select, update
from sqlalchemy.exc import InterfaceError

from app.worker._async import task_session

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"https?://\S+")
_SECRET_RE = re.compile(r"(?i)\b(access_token|auth_token|id_token|refresh_token|api[_-]?key|secret|password|bearer)\b\s*[=:]\s*\S+")


def _redact_error(err) -> str:
    """Strip URLs and token-like secrets from an actor error before it is
    persisted to meta_data.last_error; capped at 200 chars."""
    s = _URL_RE.sub("<url>", str(err or ""))
    s = _SECRET_RE.sub(lambda m: m.group(1) + "=<redacted>", s)
    return re.sub(r"\s+", " ", s).strip()[:200]


async def _preflight_comment(action, db) -> str | None:
    """Last-line guard for a stored comment draft before any actor posts it.

    Normalises LLM wrappers (``{"comment": ...}``, code fences) in place and
    re-checks groundedness against the source post. Returns a skip reason,
    or ``None`` when the draft is safe to post.
    """
    from app.models.engagement import EngagementCandidate
    from app.services.engagement_grounding import comment_style_check, groundedness_check, normalize_llm_comment

    draft = normalize_llm_comment(action.comment_draft or "")
    if draft is None:
        return "malformed draft"
    if draft != action.comment_draft:
        action.comment_draft = draft
    cand = (await db.execute(select(EngagementCandidate).where(EngagementCandidate.post_id == action.target_post_id))).scalars().first()
    source = (getattr(action, "meta_data", None) or {}).get("commenter_text") or getattr(cand, "post_text", "") or ""
    pinned = (getattr(cand, "meta_data", None) or {}).get("pinned_media")
    ok, reason = groundedness_check(draft, source, pinned_media=pinned)
    if not ok:
        return f"ungrounded: {reason}"
    ok, reason = comment_style_check(draft)
    return None if ok else f"style: {reason}"


@shared_task(name="app.worker.tasks.engagement.dispatch_engagements", bind=True, max_retries=1)
def dispatch_engagements(self, limit: int = 10):
    from app.worker._async import run_async

    return run_async(_run(limit))


async def _run(limit: int):
    from app.core.config import get_settings
    from app.models.engagement import EngagementAction, EngagementCandidate
    from app.services.dmr import call_dmr_chat
    from app.services.engagement import (
        EngagementCandidate as Cand,
    )
    from app.services.engagement import (
        build_3c_prompt,
        comment_require_approval,
        queue_engagement,
    )
    from app.services.engagement_grounding import comment_style_check, groundedness_check, normalize_llm_comment
    from app.worker._async import task_session

    async with task_session() as db:
        # 1. score unscored candidates → queue actions
        fresh = (await db.execute(select(EngagementCandidate).where(EngagementCandidate.scored == False).limit(50))).scalars().all()  # noqa: E712
        for c in fresh:
            age = (c.ingested_at - c.posted_at).total_seconds()
            res = await queue_engagement(
                Cand(
                    platform=c.platform,
                    author_handle=c.author_handle,
                    author_name=c.author_name,
                    post_id=c.post_id,
                    post_text=c.post_text,
                    posted_seconds_ago=max(age, 0),
                    connection_tier=c.connection_tier,
                    is_followed=c.is_followed,
                    is_connection=c.is_connection,
                    in_crm=c.in_crm,
                    meta_data=c.meta_data or {},
                ),
                db,
            )
            # Daily-cap skips are retryable — marking them scored would
            # consume the candidate permanently without ever acting.
            if not (res or {}).get("queued_for_tomorrow"):
                c.scored = True
        await db.commit()

        # expire stale human-gate items — a draft older than 7d is dead
        # content; the post it commented on is no longer fresh anyway.
        # Gated reposts expire faster (ENGAGE_REPOST_GATE_TTL_H, default
        # 48h): they carry no draft to review and clog the queue, while the
        # paired like queued alongside already delivered the signal.
        from datetime import timedelta

        stale_cutoff = datetime.now(UTC) - timedelta(days=7)
        repost_cutoff = datetime.now(UTC) - timedelta(hours=int(os.environ.get("ENGAGE_REPOST_GATE_TTL_H", "48")))
        stale = (
            (
                await db.execute(
                    select(EngagementAction).where(
                        EngagementAction.status == "pending_human_gate",
                        or_(
                            EngagementAction.created_at < stale_cutoff,
                            (EngagementAction.action == "repost") & (EngagementAction.created_at < repost_cutoff),
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        for a in stale:
            a.status = "expired"
        if stale:
            await db.commit()

        # auto-approve repost actions scoring >= the gate threshold — high-
        # confidence reposts skip the human review queue (post_autoapprove pattern).
        # COMMENT_REQUIRE_APPROVAL (default on) disables the promotion:
        # reposts are outward-facing and always need a human click.
        hi = (
            (
                await db.execute(
                    select(EngagementAction).where(
                        EngagementAction.action == "repost", EngagementAction.status == "pending_human_gate", EngagementAction.score >= 8.0
                    )
                )
            )
            .scalars()
            .all()
        )
        if hi and not comment_require_approval():
            for a in hi:
                # 'approved' is reserved for explicit human approval
                # (meta_data.approved_via='human'); the autopilot path
                # re-enters dispatch as 'pending' with its own marker.
                a.status = "pending"
                md = dict(a.meta_data or {})
                md["approved_via"] = "autopilot"
                a.meta_data = md
            await db.commit()

        # 1b. serena gate review — DMR-powered review of pending_human_gate
        # comment actions so the queue drains without a human click. Strict
        # rubric: grounded in the post (re-verified), on-voice for the brand,
        # conversational 3C form, no invented facts. High-confidence approvals
        # promote to 'pending' (approved_via='serena_review'); clear failures
        # park as 'skipped'; anything uncertain stays gated for a human.
        if os.environ.get("ENGAGE_SERENA_REVIEW", "1") not in ("0", "false", "off"):
            gated_comments = (
                (
                    await db.execute(
                        select(EngagementAction)
                        .where(
                            EngagementAction.status == "pending_human_gate",
                            EngagementAction.action == "comment",
                            EngagementAction.comment_draft.isnot(None),
                        )
                        .order_by(EngagementAction.created_at.asc())
                        .limit(int(os.environ.get("ENGAGE_SERENA_REVIEW_BATCH", "12")))
                    )
                )
                .scalars()
                .all()
            )
            reviewed = 0
            for a in gated_comments:
                preflight = await _preflight_comment(a, db)
                if preflight:
                    a.status = "skipped"
                    md = dict(a.meta_data or {})
                    md["skip_reason"] = f"serena_review preflight: {preflight}"
                    a.meta_data = md
                    reviewed += 1
                    continue
                cand = (await db.execute(select(EngagementCandidate).where(EngagementCandidate.post_id == a.target_post_id))).scalars().first()
                source_text = (cand.post_text if cand else "") or ""
                rubric_system = (
                    "You are the strict brand-voice reviewer for Cloudless social engagement. "
                    "Review the comment draft against the original post. Criteria: "
                    "(1) references something SPECIFIC from the post — no generic praise; "
                    "(2) ends conversation-forward (question or invitation) in the 3C style; "
                    "(3) no invented facts, numbers, or claims absent from the post; "
                    "(4) no LLM slop (delve, leverage, showcasing, 'in today\\'s fast-paced world'); "
                    "(5) reads like a sharp human peer, not a brand shilling itself; "
                    "(6) REJECT jargon injection — tech buzzphrases (edge-data sync, D1/R2, cold layout, "
                    "latency floors) shoehorned into posts whose topic has nothing to do with that infrastructure "
                    "(verified pattern 2026-12-09: motorcycle/kindness posts getting edge-sync questions — "
                    "instant bot smell). "
                    "Answer EXACTLY one word: APPROVE, REJECT, or ESCALATE."
                )
                prompt = f"ORIGINAL POST:\n{source_text[:1200]}\n\nCOMMENT DRAFT:\n{(a.comment_draft or '')[:600]}"
                verdict = None
                try:
                    resp = await call_dmr_chat(
                        prompt,
                        system=rubric_system,
                        max_tokens=8,
                        temperature=0.1,
                        timeout=45,
                    )
                    text_out = (resp.get("text") or resp.get("content") or "").strip().upper()
                    for v in ("APPROVE", "REJECT", "ESCALATE"):
                        if v in text_out:
                            verdict = v
                            break
                except Exception as exc:  # DMR down — leave everything gated
                    logger.warning("serena_review dmr error: %s", _redact_error(exc))
                    break
                md = dict(a.meta_data or {})
                if verdict == "APPROVE" and (a.score or 0) >= float(os.environ.get("ENGAGE_SERENA_APPROVE_MIN_SCORE", "7")):
                    a.status = "pending"
                    md["approved_via"] = "serena_review"
                    a.meta_data = md
                    reviewed += 1
                elif verdict == "REJECT":
                    a.status = "skipped"
                    md["skip_reason"] = "serena_review: rejected by brand-voice rubric"
                    a.meta_data = md
                    reviewed += 1
                # ESCALATE / unreadable verdict / low score — stays gated
            if reviewed:
                await db.commit()
                logger.info("serena_review: %d gated comments resolved", reviewed)

        # 1c. serena repost review — the lane above only drains gated
        # comments; gated reposts had no reviewer at all, so every repost
        # expired at the 48h gate TTL without ever reaching an actor
        # (verified 2026-12-12: twitter 103 expired / 0 acted, instagram
        # 28/0, linkedin 34/0 — the 3x action was a dead pipe). Reposts
        # carry no draft, so the rubric is amplification-fit: is this post
        # on-brand and safe for cloudless.gr to amplify? APPROVE promotes
        # to 'pending' (approved_via='serena_review' — the dispatch guard
        # accepts it), REJECT parks as 'skipped', ESCALATE stays gated.
        if os.environ.get("ENGAGE_SERENA_REPOST_REVIEW", "1") not in ("0", "false", "off"):
            gated_reposts = (
                (
                    await db.execute(
                        select(EngagementAction)
                        .where(
                            EngagementAction.status == "pending_human_gate",
                            EngagementAction.action == "repost",
                        )
                        .order_by(EngagementAction.created_at.asc())
                        .limit(int(os.environ.get("ENGAGE_SERENA_REPOST_BATCH", "8")))
                    )
                )
                .scalars()
                .all()
            )
            reposts_reviewed = 0
            for a in gated_reposts:
                cand = (await db.execute(select(EngagementCandidate).where(EngagementCandidate.post_id == a.target_post_id))).scalars().first()
                source_text = (cand.post_text if cand else "") or ""
                md = dict(a.meta_data or {})
                if not source_text.strip():
                    a.status = "skipped"
                    md["skip_reason"] = "serena_review: repost source post unavailable"
                    a.meta_data = md
                    reposts_reviewed += 1
                    continue
                repost_system = (
                    "You are the strict amplification reviewer for the cloudless.gr brand "
                    "(Greek SMB digital department: cloud cost reduction, automation, applied AI engineering). "
                    "Decide whether the brand should REPOST this post to its audience. "
                    "APPROVE only when ALL hold: "
                    "(1) the post is about technology, business, entrepreneurship, AI, cloud, software, "
                    "marketing, or work/productivity — topics the brand's audience follows it for; "
                    "(2) amplifying it is safe — no politics, controversy, tragedy exploitation, adult "
                    "content, crypto/finance shilling, engagement bait, or attacks on competitors; "
                    "(3) it is substantive enough that a repost reads as curation, not noise. "
                    "REJECT personal diary slices, memes, motivational filler, and anything off-topic "
                    "for the brand audience. "
                    "Answer EXACTLY one word: APPROVE, REJECT, or ESCALATE."
                )
                prompt = f"POST BY @{a.target_author}:\n{source_text[:1200]}"
                verdict = None
                try:
                    resp = await call_dmr_chat(
                        prompt,
                        system=repost_system,
                        max_tokens=8,
                        temperature=0.1,
                        timeout=45,
                    )
                    text_out = (resp.get("text") or resp.get("content") or "").strip().upper()
                    for v in ("APPROVE", "REJECT", "ESCALATE"):
                        if v in text_out:
                            verdict = v
                            break
                except Exception as exc:  # DMR down — leave everything gated
                    logger.warning("serena_review repost dmr error: %s", _redact_error(exc))
                    break
                if verdict == "APPROVE" and (a.score or 0) >= float(os.environ.get("ENGAGE_SERENA_REPOST_APPROVE_MIN_SCORE", "7")):
                    a.status = "pending"
                    md["approved_via"] = "serena_review"
                    a.meta_data = md
                    reposts_reviewed += 1
                elif verdict == "REJECT":
                    a.status = "skipped"
                    md["skip_reason"] = "serena_review: repost rejected by amplification rubric"
                    a.meta_data = md
                    reposts_reviewed += 1
                # ESCALATE / unreadable verdict / low score — stays gated
            if reposts_reviewed:
                await db.commit()
                logger.info("serena_review: %d gated reposts resolved", reposts_reviewed)

        # 2. draft 3C comments for gated comment actions. Gated reposts are
        # pulled in the same query (comments sort first so they can't be
        # crowded out): they carry no draft, so without this the ping loop
        # never announces them and they sit invisibly until expiry.
        gated_rows = (
            (
                await db.execute(
                    select(EngagementAction)
                    .where(
                        or_(
                            (EngagementAction.action == "comment") & or_(EngagementAction.comment_draft.is_(None), EngagementAction.comment_draft == ""),
                            EngagementAction.action == "repost",
                        ),
                        EngagementAction.status == "pending_human_gate",
                    )
                    .order_by(EngagementAction.action)
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        drafts_needed = [a for a in gated_rows if a.action == "comment"]
        unnotified_reposts = [a for a in gated_rows if a.action == "repost" and (a.meta_data or {}).get("gate_notified") != "1"]
        # Prefetch every candidate up front — the DMR waits below idle the
        # DB connection long enough for asyncpg to reap it; a dead conn then
        # kills the whole pass (2026-12-01 InterfaceError incident).
        cand_by_post = (
            {
                c.post_id: c
                for c in (await db.execute(select(EngagementCandidate).where(EngagementCandidate.post_id.in_([a.target_post_id for a in drafts_needed]))))
                .scalars()
                .all()
            }
            if drafts_needed
            else {}
        )
        row_state: list = []
        for a in drafts_needed:
            cand = cand_by_post.get(a.target_post_id)
            if not cand:
                continue
            from app.services.engagement import classify_vector, min_draft_score, quality_gate

            vector, override = classify_vector(cand.author_name + " " + cand.author_handle, cand.post_text)
            reply_ctx = (getattr(a, "meta_data", None) or {}).get("commenter_text")
            if reply_ctx:
                # Buying-signal reply — drafted against the commenter's own
                # words, not the post body, and posted as the owning account.
                _platform_name = {
                    "linkedin": "LinkedIn company page",
                    "instagram": "Instagram",
                    "facebook": "Facebook page",
                }.get(a.platform, a.platform)
                prompt = (
                    f"You are the cloudless.gr {_platform_name} replying to a comment on our own post.\n"
                    f'Comment from {a.target_author}: "{reply_ctx}"\n'
                    "Write a short, helpful reply (under 40 words): answer their point directly, "
                    "sound like a person not a brand, no hashtags, no links, no promo language. "
                    "If they ask about services, pricing, or an audit, invite them to message us "
                    "or book a free 30-min audit at cloudless.gr/contact."
                )
            else:
                prompt = build_3c_prompt(
                    cand.post_text,
                    cand.author_name or cand.author_handle,
                    voice_hints=["professional", "technical", "direct"],
                    vector_override=override,
                    pinned_media=(cand.meta_data or {}).get("pinned_media"),
                )
            draft, seo, nlp = None, 0, 0
            quality_ok, ground_reason = False, ""
            for attempt in range(2):
                hint = ""
                if attempt:
                    hint = (
                        f"\nPrevious draft scored SEO {seo}/100, NLP {nlp}/100"
                        + (f" and failed grounding: {ground_reason}" if ground_reason else "")
                        + " — raise both well above the floor by tightening wording "
                        "and adding one concrete detail. Reference ONLY facts stated "
                        "in the post; never invent stats, durations, product names, "
                        "studies, or pinned-post references."
                    )
                try:
                    resp = await call_dmr_chat(
                        prompt + hint,
                        platform="linkedin",
                        model_override=get_settings().DMR_MID_MODEL,
                        temperature=0.6,
                        max_tokens=120,
                        timeout=120,
                    )
                except Exception as exc:
                    # DMR down/cold-loading must not abort dispatch — a failed
                    # draft leaves the action pending_human_gate for next pass
                    # while pending likes still act below.
                    logger.warning("engagement draft skipped (DMR unavailable): %r", exc)
                    break
                draft = normalize_llm_comment(resp.get("text") or "")
                if not draft:
                    break
                quality_ok, seo, nlp = quality_gate(draft, a.platform, floor=min_draft_score())
                ground_reason = ""
                ok = quality_ok
                if quality_ok:
                    ok, ground_reason = groundedness_check(
                        draft,
                        reply_ctx or cand.post_text or "",
                        pinned_media=(cand.meta_data or {}).get("pinned_media"),
                    )
                if ok:
                    ok, ground_reason = comment_style_check(draft)
                if ok:
                    break
            a.comment_draft = draft
            if draft and not ok:
                if not quality_ok:
                    logger.info("engagement draft failed quality gate: seo=%s nlp=%s post=%s", seo, nlp, a.target_post_id)
                    a.status = "quality_failed"
                    a.comment_draft = None
                else:
                    # Groundedness failed after the retry — park the row for
                    # audit instead of letting an invented detail reach a human
                    # or (worse) an auto-approved actor.
                    md = dict(a.meta_data or {})
                    md["skip_reason"] = f"ungrounded: {ground_reason}"
                    md["rejected_draft"] = draft
                    a.meta_data = md
                    a.status = "skipped"
                    a.comment_draft = None
                    logger.info("engagement draft failed grounding: %s post=%s", ground_reason, a.target_post_id)
            row_state.append((a, a.status, a.comment_draft, a.meta_data))
        try:
            await db.commit()
        except InterfaceError:
            # The DMR waits reaped the connection mid-loop — rollback
            # restores a live one; row state is re-applied and committed.
            logger.warning("engagement draft commit lost DB conn — retrying")
            await db.rollback()
            for obj, st, dr, md in row_state:
                obj.status, obj.comment_draft, obj.meta_data = st, dr, md
            await db.commit()

        # real-time per-item gate pings — dedicated channel webhook with
        # native deep links (platform:// schemes open the mobile app)
        # Ping only the rows drafted in this sweep, so each gated comment is
        # announced once. Re-querying every pending_human_gate row from the
        # last 2h re-sent <!channel> for the same items on every beat tick.
        # Reposts carry no draft — each is pinged once via gate_notified so
        # it can be approved while the post is still fresh.
        ping_rows = [a for a in drafts_needed if a.comment_draft] + unnotified_reposts
        if ping_rows:
            try:
                from app.core.config import get_settings
                from app.services.slack_notifications import _post_slack_text

                cfg = get_settings()
                hook = os.environ.get("SLACK_ENGAGEMENT_WEBHOOK_URL") or cfg.SLACK_ALERTS_WEBHOOK_URL
                chan = os.environ.get("SLACK_ENGAGEMENT_CHANNEL_ID") or cfg.SLACK_ALERTS_CHANNEL_ID
                deeplink = {
                    "linkedin": "linkedin://feed",
                    "instagram": "instagram://app",
                    "facebook": "fb://feed",
                    "tiktok": "snssdk1233://",
                    "twitter": "twitter://timeline",
                    "threads": "instagram://app",
                    "bluesky": "bluesky://",
                }
                for a in ping_rows:
                    dl = deeplink.get(a.platform, "")
                    draft = a.comment_draft[:140] + "…" if (a.comment_draft and len(a.comment_draft) > 140) else (a.comment_draft or "")
                    quote_line = f"> _{draft}_\n" if draft else ""
                    await _post_slack_text(
                        webhook_url=hook,
                        token=os.environ.get("SLACK_BOT_TOKEN", ""),
                        channel_id=chan,
                        purpose="engagement gate",
                        text=(
                            f"<!channel> :hourglass_flowing_sand: *{a.platform.title()} "
                            f"{a.action} draft → @{a.target_author}* "
                            f"(score {a.score:.1f})\n"
                            f"{quote_line}" + (f"<{dl}|📱 Open source post> · " if dl else "") + "<https://cloudless.gr/admin/socialauto|"
                            "⚡ Open Control Gate>"
                        ),
                    )
                    try:
                        from app.services.telegram_notify import send_telegram

                        await send_telegram(
                            f"⏳ {a.platform} {a.action} → @{a.target_author} (score {a.score:.1f})\n\n{draft}\n\ncloudless.gr/admin/socialauto"
                        )
                    except Exception:
                        pass
                    a.meta_data = {**(a.meta_data or {}), "gate_notified": "1"}
            except Exception as exc:  # noqa: BLE001 — alerting never breaks the task
                logger.warning("gate alert failed: %s", exc)

        # 3. dispatch auto-approved actions (likes) in score order
        from app.services.engagement_actors import (
            bluesky_actor,
            fb_actor,
            ig_actor,
            linkedin_actor,
            skool_actor,
            threads_actor,
            tiktok_actor,
            x_actor,
        )

        actors = {
            "twitter": x_actor.act,
            "threads": threads_actor.act,
            "linkedin": linkedin_actor.act,
            "instagram": ig_actor.act,
            "facebook": fb_actor.act,
            "tiktok": tiktok_actor.act,
            "bluesky": bluesky_actor.act,
            "skool": skool_actor.act,
        }
        # 'approved' rows dispatch ONLY with an explicit human marker —
        # meta_data.approved_via == 'human' (stamped by POST
        # /engagement/{id}/approve). Anything parked in 'approved' without
        # it is inert; count them once per sweep so the stranded set stays
        # visible in logs.
        from sqlalchemy import func

        unmarked_approved = (
            await db.execute(
                select(func.count())
                .select_from(EngagementAction)
                .where(
                    EngagementAction.status == "approved",
                    func.coalesce(EngagementAction.meta_data["approved_via"].astext, "") != "human",
                )
            )
        ).scalar() or 0
        if unmarked_approved:
            logger.warning(
                "engagement dispatch: %d 'approved' rows lack approved_via='human' — not dispatching",
                unmarked_approved,
            )

        rows = (
            (
                await db.execute(
                    select(EngagementAction)
                    .where(
                        EngagementAction.status.in_(["pending", "pending_actor"])
                        | ((EngagementAction.status == "approved") & (EngagementAction.meta_data["approved_via"].astext == "human")),
                        EngagementAction.action != "duet_flag",
                    )
                    .order_by(EngagementAction.score.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        done, failed = [], []
        for r in rows:
            # Capture scalar state BEFORE any rollback. SQLAlchemy expires ORM
            # instances on rollback even when commit expiry is disabled, so
            # touching ``r`` in the exception path can emit implicit IO and
            # raise MissingGreenlet under asyncio. Rollback handlers below use
            # only these primitives plus explicit Core UPDATE statements.
            row_id = getattr(r, "id", None)
            row_author = str(getattr(r, "target_author", "") or "")
            row_meta = dict(getattr(r, "meta_data", None) or {})
            try:
                actor = actors.get(r.platform)
                if not actor:
                    r.status = "pending_actor"
                    failed.append(f"{r.platform}:no-actor")
                    continue
                # Human gate: with COMMENT_REQUIRE_APPROVAL on (default), gated
                # actions only reach an actor when approved — human via
                # POST /engagement/{id}/approve (meta_data.approved_via='human')
                # or the serena_review rubric lane ('serena_review'). Without
                # the second lane an APPROVE'd row would re-gate every sweep
                # and loop forever burning a DMR call each pass.
                approved_via = (r.meta_data or {}).get("approved_via")
                if comment_require_approval() and r.action in ("comment", "repost", "duet_flag") and approved_via not in ("human", "serena_review"):
                    r.status = "pending_human_gate"
                    continue
                # 'approved' is human-only — belt-and-braces guard behind the
                # SQL filter above so an unmarked row can never reach an actor.
                if r.status == "approved" and (r.meta_data or {}).get("approved_via") != "human":
                    continue
                # Last-line draft guard: normalise stored wrappers and re-check
                # grounding against the source post before any actor posts it.
                if r.action == "comment" and r.comment_draft:
                    guard_reason = await _preflight_comment(r, db)
                    if guard_reason:
                        md = dict(r.meta_data or {})
                        md["skip_reason"] = guard_reason
                        md["rejected_draft"] = r.comment_draft
                        r.meta_data = md
                        r.status = "skipped"
                        r.comment_draft = None
                        failed.append(f"{r.target_author}:{guard_reason[:60]}")
                        continue
                res = await actor(r, db)
                if res.get("ok"):
                    r.status = "acted"
                    r.acted_at = datetime.now(UTC)
                    done.append(f"{r.platform}:{r.action}@{r.target_author}")
                    if r.platform == "linkedin":
                        # Engage-then-connect: member acts accrue on the
                        # prospect's registry row — the warm-invite lane
                        # fires once signals.engaged crosses the threshold.
                        try:
                            from app.services.engagement import bump_prospect_engaged

                            await bump_prospect_engaged(r.target_author, db)
                        except Exception:
                            pass
                else:
                    md = dict(r.meta_data or {})
                    md["last_error"] = _redact_error(res.get("error", "?"))
                    if res.get("skip"):
                        md["skip_count"] = int(md.get("skip_count") or 0) + 1
                        r.status = "failed" if md["skip_count"] >= 12 else "pending_actor"
                    else:
                        r.status = "failed"
                    r.meta_data = md
                    failed.append(f"{r.target_author}:{res.get('error', '?')[:60]}")
            except InterfaceError:
                # DMR/sidecar waits idle the pooled conn until asyncpg reaps
                # it — rollback clears the dead conn and the row retries on
                # the next beat instead of killing the whole pass. Rollback
                # expires ORM objects even when expire_on_commit=False; never
                # touch the expired row afterwards.
                await db.rollback()
                failed.append(f"{row_author}:db-conn-lost")
            except (httpx.HTTPError, OSError) as exc:
                # Transient transport failure (sidecar/DMR/network drop). One
                # lane's dead socket must not abort the sweep — every other
                # platform's pending rows would starve behind it. Roll back,
                # record the error through an explicit UPDATE, leave the row
                # pending for the next pass, and avoid implicit ORM refreshes.
                await db.rollback()
                md = dict(row_meta)
                md["last_error"] = _redact_error(exc)
                if row_id is not None:
                    await db.execute(update(EngagementAction).where(EngagementAction.id == row_id).values(meta_data=md))
                else:
                    # Unit fakes are detached namespaces without a primary key;
                    # production rows always take the explicit UPDATE branch.
                    r.meta_data = md
                failed.append(f"{row_author}:{type(exc).__name__}")
        try:
            await db.commit()
        except InterfaceError:
            await db.rollback()
            logger.warning("engagement dispatch commit lost DB conn — row states retry next pass")
        return {"scored": len(fresh), "drafted": len(drafts_needed), "dispatched": done, "failed": failed}


ENGAGE_KEYWORDS = [
    "SMB IT support",
    "small business IT",
    "digital agency automation",
    "website maintenance small business",
    "affordable web design",
    "IT services SMB",
    "cloud hosting small business",
]


@shared_task(name="app.worker.tasks.engagement.engagement_ingest", bind=True, max_retries=1)
def engagement_ingest(self, limit: int = 20):
    """Feed the funnel — search X for keyword matches → EngagementCandidate rows."""
    from datetime import datetime

    from app.models.engagement import EngagementCandidate
    from app.services.brand_monitoring import search_twitter_mentions

    async def _run():
        env = dict(os.environ)
        if os.path.exists("/app/.env"):
            env.update(dict(x.split("=", 1) for x in open("/app/.env").read().splitlines() if "=" in x and not x.startswith("#")))
        bearer = env.get("TWITTER_BEARER_TOKEN", "") or env.get("X_BEARER_TOKEN", "")
        if not bearer:
            return {"ingested": 0, "reason": "no bearer"}
        seen = set()
        n = 0
        async with task_session() as db:
            have = (await db.execute(select(EngagementCandidate.post_id))).scalars().all()
            seen = set(have)
            for kw in ENGAGE_KEYWORDS:
                for m in await search_twitter_mentions(kw, bearer, max_results=10):
                    pid = (m.get("url") or "").rsplit("/", 1)[-1]
                    if not pid or pid in seen:
                        continue
                    db.add(
                        EngagementCandidate(
                            platform="twitter",
                            author_handle=m.get("author", ""),
                            post_id=pid,
                            post_text=m.get("content", "")[:2000],
                            posted_at=datetime.fromisoformat(m["mentioned_at"].replace("Z", "+00:00")) if m.get("mentioned_at") else datetime.utcnow(),
                            meta_data={"source": "keyword", "keyword": kw, "engagement": m.get("engagement", 0)},
                        )
                    )
                    seen.add(pid)
                    n += 1
                    if n >= limit:
                        break
                if n >= limit:
                    break
            await db.commit()
        return {"ingested": n}

    from app.worker._async import run_async
    from app.worker.tasks._ingest_artifact import record_ingest_artifact

    result = run_async(_run())
    run_async(record_ingest_artifact("ingest-keywords", result or {}))
    return result
