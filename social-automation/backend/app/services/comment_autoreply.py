"""Full-auto inbound comment replies — owner directive 2026-12-12.

When a person comments on one of OUR published posts (Company Page, FB Page,
IG business media), this lane drafts a grounded reply with the local DMR and
posts it through the official platform API — no human click. The user
explicitly chose full-auto; the safety contract is therefore entirely in
these guardrails:

1. ``COMMENT_AUTOREPLY_ENABLED`` (default **false**) — master kill switch.
2. Never-reply buckets: spam, abuse/hate, legal threats, refund/payment
   demands, personal-data exposure. Spam/abuse is silently ignored;
   escalate-buckets alert P2 Telegram instead of replying publicly.
3. Never reply to our own accounts or to a comment we already answered
   (analytics_events dedupe, one reply per comment, ever).
4. Every draft must pass the same three gates outbound engagement uses:
   ``quality_gate`` + ``groundedness_check`` + ``comment_style_check``.
   A draft that fails ANY gate is dropped — silence is always safer than
   a bad public reply.
5. Human pacing: caps per run and per hour, small jittered delays between
   posts (bot-guardrails doctrine).
6. Pricing/commercial questions get the funnel CTA (free audit), never
   invented numbers — real-numbers-only rule applies to replies too.

Platform coverage (first wave): LinkedIn org (CM API), Facebook Page
(Graph), Instagram business (Graph). X reading is pay-gated; TikTok/Threads
are follow-ups.
"""

from __future__ import annotations

import logging
import os
import random
import re
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

# ── Env contract ─────────────────────────────────────────────────────────


def autoreply_enabled() -> bool:
    return (os.getenv("COMMENT_AUTOREPLY_ENABLED", "false") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def autoreply_platforms() -> set[str]:
    raw = os.getenv("COMMENT_AUTOREPLY_PLATFORMS", "linkedin,facebook,instagram")
    return {p.strip().lower() for p in raw.split(",") if p.strip()}


def max_per_run() -> int:
    return int(os.getenv("COMMENT_AUTOREPLY_MAX_PER_RUN", "8"))


def max_per_hour() -> int:
    return int(os.getenv("COMMENT_AUTOREPLY_MAX_PER_HOUR", "10"))


def max_post_age_days() -> int:
    return int(os.getenv("COMMENT_AUTOREPLY_MAX_POST_AGE_D", "14"))


def scan_post_count() -> int:
    return int(os.getenv("COMMENT_AUTOREPLY_SCAN_POSTS", "10"))


# The owner's personal IG is never a business automation surface (standing
# owner directive). Keep it excluded even if an env override accidentally
# names it; the default business identity is cloudless.gr only.
PERSONAL_IG_USERNAMES = {"t_baltzakis"}


def business_ig_usernames() -> set[str]:
    raw = os.getenv("COMMENT_AUTOREPLY_IG_USERNAMES", "cloudless.gr")
    return {u.strip().lower().lstrip("@") for u in raw.split(",") if u.strip()} - PERSONAL_IG_USERNAMES


def ig_account_allowed(username: str | None) -> bool:
    u = (username or "").strip().lower().lstrip("@")
    return bool(u) and u not in PERSONAL_IG_USERNAMES and u in business_ig_usernames()


# ── Classification guardrails ────────────────────────────────────────────

# Hard never-reply: abuse, hate, legal, money demands, doxxing. These never
# get a public answer regardless of how polite the phrasing is.
_ESCALATE_RE = re.compile(
    r"(lawyer|attorney|sue you|lawsuit|legal action|refund|money back|chargeback|"
    r"scam|fraud|rip ?off|stolen|credit card|invoice me|receipt|"
    r"προσφυγ|νομικ|απατεώνα|απάτη|επιστροφή χρημάτων)",
    re.IGNORECASE,
)
_ABUSE_RE = re.compile(
    r"(fuck|shit|bitch|asshole|idiot|moron|stupid|hate you|kill yourself|"
    r"malaka|malakaς|γαμώ|πούστη|ηλίθιε)",
    re.IGNORECASE,
)
_SPAM_RE = re.compile(
    r"(check my (profile|page|link)|follow me|sub4sub|f4f|dm me for|crypto|forex|"
    r"bit\.ly|tinyurl|whatsapp me|telegram me|make money|passive income|"
    r"promote it on|promotion on|pay for promo)",
    re.IGNORECASE,
)
# Pricing interest is a LEAD, not an escalation — it gets the funnel CTA
# answer, never invented numbers.
_PRICING_RE = re.compile(
    r"\b(?:how much|price|pricing|cost|costs|quote|quotes|rate|rates|fee|fees|τιμή|τιμές|κόστος|κοστολόγ)",
    re.IGNORECASE,
)
_QUESTION_RE = re.compile(r"\?\s*$|\?\s|^(what|how|why|when|where|which|can|do|does|is|are|could|would)\b", re.IGNORECASE)


def classify_inbound(text: str) -> str:
    """Bucket an inbound comment on OUR post.

    Returns one of: spam | abuse | escalate | pricing | question | praise | other.
    Order matters — abuse/escalate outrank everything.
    """
    t = (text or "").strip()
    if not t:
        return "other"
    if _ABUSE_RE.search(t):
        return "abuse"
    if _ESCALATE_RE.search(t):
        return "escalate"
    if _SPAM_RE.search(t):
        return "spam"
    if _PRICING_RE.search(t):
        return "pricing"
    if _QUESTION_RE.search(t):
        return "question"
    low = t.lower()
    if any(
        w in low
        for w in (
            "great",
            "awesome",
            "love",
            "nice",
            "thanks",
            "thank you",
            "amazing",
            "congrats",
            "well done",
            "impressive",
            "useful",
            "bravo",
            "ευχαριστ",
            "συγχαρητ",
            "μπράβο",
            "τέλειο",
            "καταπληκτ",
        )
    ):
        return "praise"
    return "other"


# Buckets that get an auto-reply. praise/other/questions are the bread and
# butter; pricing gets the funnel CTA answer. spam/abuse/escalate never do.
REPLY_BUCKETS = {"question", "praise", "other", "pricing"}
SILENT_BUCKETS = {"spam", "abuse"}  # never even alert — pure noise
ALERT_BUCKETS = {"escalate"}  # P2 Telegram, human replies if at all


def should_reply(bucket: str) -> bool:
    return bucket in REPLY_BUCKETS


# ── Drafting ─────────────────────────────────────────────────────────────

_LEN_CAP = {"linkedin": 300, "facebook": 280, "instagram": 220}


def build_reply_prompt(
    comment_text: str,
    post_text: str,
    author_name: str,
    platform: str,
    bucket: str,
) -> str:
    cap = _LEN_CAP.get(platform, 280)
    pricing_clause = ""
    if bucket == "pricing":
        pricing_clause = (
            "\n- PRICING QUESTION: never invent numbers. Point them to the free "
            "30-minute audit at https://cloudless.gr/contact as the way to scope "
            "their exact case."
        )
    return f"""Write a reply to {author_name}'s comment on OUR {platform} post. Rules:
- You are the cloudless.gr team voice: direct, warm, expert, plain English. Never corporate filler.
- Answer the commenter FIRST in one line. If they asked something the post already covers,
  answer from the post — never invent facts, features, prices, or metrics.
- Under {cap} characters. No hashtags. No emojis unless the commenter used them first. No em dashes.
- End with a light invitation to continue (a question or an offer), not a sales pitch.
- If a link is truly useful, the only allowed links are cloudless.gr ones.
- Never say "I", this is the company voice; never admit being an AI.{pricing_clause}

OUR POST (grounding):
\"\"\"{post_text[:800]}\"\"\"

{author_name}'S COMMENT:
\"\"\"{comment_text[:500]}\"\"\"

Write ONLY the reply text, nothing else."""


async def draft_reply(
    comment_text: str,
    post_text: str,
    author_name: str,
    platform: str,
    bucket: str,
) -> tuple[str | None, str]:
    """DMR-draft a reply. Returns (draft, reject_reason).

    Every layer of the outbound-engagement safety pipeline is reused:
    normalize → quality_gate → groundedness_check → comment_style_check.
    Any failure returns (None, reason) — the caller records and moves on.
    """
    from app.core.config import get_settings
    from app.services.dmr import call_dmr_chat
    from app.services.engagement import min_draft_score, quality_gate
    from app.services.engagement_grounding import (
        comment_style_check,
        groundedness_check,
        normalize_llm_comment,
    )

    prompt = build_reply_prompt(comment_text, post_text, author_name, platform, bucket)
    draft = ""
    reason = "no-draft"
    for _attempt in range(2):
        try:
            resp = await call_dmr_chat(
                prompt,
                platform=platform,
                model_override=get_settings().DMR_MID_MODEL,
                temperature=0.5,
                max_tokens=150,
                timeout=120,
            )
        except Exception as exc:
            logger.warning("autoreply draft skipped (DMR unavailable): %r", exc)
            return None, "dmr-unavailable"
        draft = normalize_llm_comment(resp.get("text") or "")
        if not draft:
            reason = "empty-draft"
            continue
        quality_ok, _seo, _nlp = quality_gate(draft, platform, floor=min_draft_score())
        if not quality_ok:
            reason = "quality-gate"
            continue
        ground_ok, ground_reason = groundedness_check(draft, comment_text + "\n" + post_text)
        if not ground_ok:
            reason = f"ungrounded: {ground_reason}"
            continue
        style_ok, style_reason = comment_style_check(draft)
        if not style_ok:
            reason = f"style: {style_reason}"
            continue
        cap = _LEN_CAP.get(platform, 280)
        if len(draft) > cap * 2:  # hard sanity cap, generous — never post an essay
            reason = "too-long"
            continue
        return draft, ""
    return None, reason


# ── Small shared helpers ─────────────────────────────────────────────────

EVENT_TYPE = "comment_autoreply"


def event_key(platform: str, comment_id: str) -> str:
    return f"comment:{platform}:{comment_id}"


async def already_processed(db, team_id, platform: str, comment_id: str) -> bool:
    from sqlalchemy import select

    from app.models.analytics import AnalyticsEvent

    row = (
        await db.execute(
            select(AnalyticsEvent.id)
            .where(
                AnalyticsEvent.event_type == EVENT_TYPE,
                AnalyticsEvent.platform_event_id == event_key(platform, comment_id),
                AnalyticsEvent.team_id == team_id,
            )
            .limit(1)
        )
    ).first()
    return row is not None


async def record_event(
    db,
    team_id,
    platform: str,
    comment_id: str,
    outcome: str,
    detail: dict[str, Any],
) -> None:
    """One analytics_events row per comment, written on FIRST sighting —
    the row existing at all is the dedupe marker; ``outcome`` in meta_data
    says what happened (replied / skipped-bucket / draft-failed / alerted).
    """
    from app.models.analytics import AnalyticsEvent

    db.add(
        AnalyticsEvent(
            team_id=team_id,
            event_type=EVENT_TYPE,
            platform=platform,
            platform_event_id=event_key(platform, comment_id),
            occurred_at=datetime.now(UTC),
            meta_data={"outcome": outcome, **detail},
        )
    )


async def replies_last_hour(db, team_id) -> int:
    from sqlalchemy import func, select

    from app.models.analytics import AnalyticsEvent

    cutoff = datetime.now(UTC) - timedelta(hours=1)
    row = await db.execute(
        select(func.count(AnalyticsEvent.id)).where(
            AnalyticsEvent.event_type == EVENT_TYPE,
            AnalyticsEvent.team_id == team_id,
            AnalyticsEvent.created_at >= cutoff,
            AnalyticsEvent.meta_data["outcome"].astext == "replied",
        )
    )
    return int(row.scalar() or 0)


async def pacing_delay() -> None:
    """Human-paced spacing between public replies (bot-guardrails doctrine)."""
    import asyncio

    await asyncio.sleep(random.uniform(20.0, 75.0))


async def alert_escalation(platform: str, author: str, text: str, post_url: str) -> None:
    try:
        from app.services.slack_notifications import send_telegram_alert

        await send_telegram_alert(
            "P2",
            f"⚠️ Sensitive comment on {platform} — needs YOUR judgment, no auto-reply posted.\n{author}: {text[:220]}\n{post_url or ''}",
        )
    except Exception as exc:  # alerting must never break the sweep
        logger.warning("autoreply escalation alert failed: %r", exc)


# ── Platform fetch/reply adapters ────────────────────────────────────────


async def fetch_linkedin_comments() -> list[dict[str, Any]]:
    """Comments on the org page's recent posts via the CM lane."""
    from app.services import linkedin_community

    res = await linkedin_community.org_post_comments(
        max_posts=scan_post_count(),
        max_age_h=max_post_age_days() * 24.0,
    )
    out = []
    for c in res.get("comments") or []:
        out.append(
            {
                "comment_id": c.get("comment_id") or "",
                "comment_urn": c.get("comment_urn") or "",
                "post_ref": c.get("post_urn") or "",
                "post_text": c.get("post_text") or "",
                "post_url": c.get("post_url") or "",
                "author": c.get("actor") or "",
                "text": c.get("text") or "",
            }
        )
    return [c for c in out if c["comment_id"]]


async def reply_linkedin(comment: dict[str, Any], text: str) -> dict[str, Any]:
    from app.services import linkedin_feed

    ctx = await linkedin_feed.org_ctx()
    if not ctx:
        return {"error": "no-org-context"}
    _token, actor = ctx
    return await linkedin_feed.comment(
        actor,
        comment["post_ref"],
        text,
        parent_comment=comment.get("comment_urn") or None,
    )


async def _decrypt(account) -> str:
    from app.core.security import decrypt_token

    raw = bytes(account.access_token_enc) if not isinstance(account.access_token_enc, bytes) else account.access_token_enc
    return decrypt_token(raw)


async def fetch_instagram_comments(db, team_id) -> list[dict[str, Any]]:
    """Comments on recent IG business media for connected instagram accounts."""
    from sqlalchemy import select

    from app.models.social_account import SocialAccount
    from app.services.instagram_api import InstagramAPIClient

    accounts = (
        (
            await db.execute(
                select(SocialAccount).where(
                    SocialAccount.team_id == team_id,
                    SocialAccount.platform == "instagram",
                    SocialAccount.status == "active",
                )
            )
        )
        .scalars()
        .all()
    )
    out: list[dict[str, Any]] = []
    for acc in accounts:
        if not ig_account_allowed(acc.username):
            continue
        try:
            token = await _decrypt(acc)
        except Exception:
            continue
        client = InstagramAPIClient(
            access_token=token,
            ig_user_id=acc.account_id,
            use_business_login_api=(getattr(acc, "meta_data", None) or {}).get("login_type") == "business_login",
        )
        try:
            media = await client.list_recent_media(limit=scan_post_count())
        except Exception as exc:
            logger.info("autoreply ig media list failed for %s: %r", acc.account_id, exc)
            continue
        cutoff = datetime.now(UTC) - timedelta(days=max_post_age_days())
        for m in media:
            try:
                ts = datetime.fromisoformat((m.get("timestamp") or "").replace("Z", "+00:00"))
                if ts < cutoff:
                    continue
            except Exception:
                pass
            if not (m.get("comments_count") or 0):
                continue
            try:
                comments = await client.list_comments(m["id"], limit=50)
            except Exception as exc:
                logger.info("autoreply ig comments failed for media %s: %r", m.get("id"), exc)
                continue
            own_username = (acc.username or "").lower().lstrip("@")
            for c in (comments or {}).get("data") or []:
                cuser = (c.get("username") or "").lower().lstrip("@")
                # Never ingest our own comments/replies as reply targets —
                # without this the lane would answer itself in a loop.
                if own_username and cuser == own_username:
                    continue
                out.append(
                    {
                        "comment_id": c.get("id") or "",
                        "post_ref": m.get("id") or "",
                        "post_text": (m.get("caption") or "")[:800],
                        "post_url": m.get("permalink") or "",
                        "author": c.get("username") or "",
                        "author_id": c.get("username") or "",
                        "text": c.get("text") or "",
                        "_client": client,
                    }
                )
    return [c for c in out if c["comment_id"]]


async def reply_instagram(comment: dict[str, Any], text: str) -> dict[str, Any]:
    client = comment.get("_client")
    if client is None:
        return {"error": "no-client"}
    try:
        return await client.reply_to_comment(comment["comment_id"], text)
    except Exception as exc:
        return {"error": repr(exc)}


async def fetch_facebook_comments(db, team_id) -> list[dict[str, Any]]:
    """Comments on recent FB Page posts for connected facebook page accounts."""
    from sqlalchemy import select

    from app.models.social_account import SocialAccount
    from app.services.facebook_api import FacebookAPIClient

    accounts = (
        (
            await db.execute(
                select(SocialAccount).where(
                    SocialAccount.team_id == team_id,
                    SocialAccount.platform == "facebook",
                    SocialAccount.status == "active",
                )
            )
        )
        .scalars()
        .all()
    )
    out: list[dict[str, Any]] = []
    cutoff = datetime.now(UTC) - timedelta(days=max_post_age_days())
    for acc in accounts:
        try:
            token = await _decrypt(acc)
        except Exception:
            continue
        client = FacebookAPIClient(access_token=token, page_id=acc.account_id)
        try:
            posts = await client.list_page_posts(limit=scan_post_count())
        except Exception as exc:
            logger.info("autoreply fb posts list failed for page %s: %r", acc.account_id, exc)
            continue
        for p in posts:
            try:
                ts = datetime.fromisoformat((p.get("created_time") or "").replace("Z", "+00:00"))
                if ts < cutoff:
                    continue
            except Exception:
                pass
            try:
                comments = await client.list_post_comments(p["id"], limit=50)
            except Exception as exc:
                logger.info("autoreply fb comments failed for post %s: %r", p.get("id"), exc)
                continue
            for c in comments:
                # Skip top-level comments only being replied once: FB replies
                # nest under parents — we answer top-level comments only.
                if c.get("parent"):
                    continue
                # Never reply to the Page's own comments — self-loop guard.
                if (c.get("from") or {}).get("id") == acc.account_id:
                    continue
                out.append(
                    {
                        "comment_id": c.get("id") or "",
                        "post_ref": p.get("id") or "",
                        "post_text": (p.get("message") or "")[:800],
                        "post_url": p.get("permalink_url") or "",
                        "author": (c.get("from") or {}).get("name") or "",
                        "author_id": (c.get("from") or {}).get("id") or "",
                        "text": c.get("message") or "",
                        "own_page_id": acc.account_id,
                        "_client": client,
                    }
                )
    return [c for c in out if c["comment_id"]]


async def reply_facebook(comment: dict[str, Any], text: str) -> dict[str, Any]:
    client = comment.get("_client")
    if client is None:
        return {"error": "no-client"}
    try:
        return await client.reply_to_comment(comment["comment_id"], text)
    except Exception as exc:
        return {"error": repr(exc)}


FETCHERS = {
    "linkedin": lambda db, team_id: fetch_linkedin_comments(),
    "instagram": fetch_instagram_comments,
    "facebook": fetch_facebook_comments,
}
REPLIERS = {
    "linkedin": reply_linkedin,
    "instagram": reply_instagram,
    "facebook": reply_facebook,
}
