"""Outbound engagement engine — data-driven like/comment/repost.

Implements the interaction-multiplier scoring + 3C comment synthesis +
sentiment kill-switch + jitter pacing from the 2026 algorithm research.

Action value:  like=1x, repost=3x, substantive comment=5x.
Every action is scored, jittered, and (for comments/reposts) human-gated.
"""

from __future__ import annotations

import logging
import os
import random
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

ACTION_WEIGHTS = {"like": 1, "repost": 3, "comment": 5}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def comment_require_approval() -> bool:
    """COMMENT_REQUIRE_APPROVAL (default true): comments, reposts and
    duet_flags always wait for a human click — AUTONOMY_LEVEL 2/3 can never
    auto-post them. Set COMMENT_REQUIRE_APPROVAL=false to restore the old
    autonomy-dial behaviour."""
    return _env_bool("COMMENT_REQUIRE_APPROVAL", True)


def min_engage_score() -> int:
    """SEO+NLP floor for inbound target posts (ENGAGE_MIN_SCORE, default 80)."""
    return _env_int("ENGAGE_MIN_SCORE", 80)


def min_draft_score() -> int:
    """SEO+NLP floor for generated comment drafts (DRAFT_MIN_SCORE, default 65).

    Drafts are 15-45 words, so the post-oriented SEO score caps around ~70 —
    a floor of 80 would reject every draft. 65 still filters weak copy.
    """
    return _env_int("DRAFT_MIN_SCORE", 65)


# Platforms whose actor can actually perform a 'like'. Threads has no
# like/repost API endpoint and skool is post-only, so extra likes are
# never queued for them.
LIKE_PLATFORMS = {"facebook", "linkedin", "instagram", "twitter", "tiktok"}


def like_daily_cap(platform: str) -> int:
    """ENGAGE_LIKE_DAILY_CAP — per-platform daily like ceiling (default 15).

    A bare integer caps every platform; comma-separated ``platform=int``
    pairs override per platform, e.g. ``facebook=30,instagram=10``.
    """
    raw = (os.environ.get("ENGAGE_LIKE_DAILY_CAP") or "").strip()
    if not raw:
        return 15
    if "=" in raw:
        for part in raw.split(","):
            key, _, val = part.partition("=")
            if key.strip() == platform:
                try:
                    return max(0, int(val.strip()))
                except ValueError:
                    return 15
        return 15
    try:
        return max(0, int(raw))
    except ValueError:
        return 15


def quality_gate(text: str, platform: str, floor: int | None = None) -> tuple[bool, int, int]:
    """SEO + NLP floor for auto-engage — both scores must clear the minimum.

    Returns (passed, seo_overall, nlp_score); scores are 0-100.
    """
    from app.services.plain_english import sofia_nlp_score
    from app.services.seo import score_content

    minimum = floor if floor is not None else min_engage_score()
    seo = score_content(text, platform).overall
    nlp, _issues = sofia_nlp_score(text)
    return seo >= minimum and nlp >= minimum, seo, nlp


def post_quality_gate(text: str, platform: str) -> tuple[bool, int]:
    """Inbound target-post gate — SEO score only (ENGAGE_MIN_SCORE, default 80).

    NLP is skipped here on purpose: sofia_nlp_score encodes OUR copy rules
    (CTA, PS line, specifics) that strangers' posts almost never satisfy —
    requiring it would reject ~100% of inbound candidates.
    """
    from app.services.seo import score_content

    seo = score_content(text, platform).overall
    return seo >= min_engage_score(), seo


# Jitter windows per platform (seconds after target post is seen)
JITTER_RANGE = (143, 412)

# Reciprocity tiers — connections who reply/view get boosted
RYR_TIERS = {"high": 2.0, "medium": 1.0, "low": 0.3}

# Hard kill-switch terms — never auto-engage on these
KILL_SWITCH_TERMS = {
    "job loss",
    "laid off",
    "fired",
    "let go",
    "restructuring",
    "health",
    "surgery",
    "hospital",
    "cancer",
    "diagnosis",
    "died",
    "death",
    "passing",
    "funeral",
    "grief",
    "mourning",
    "divorce",
    "breakup",
    "crisis",
}


@dataclass
class EngagementCandidate:
    platform: str
    author_handle: str
    author_name: str
    post_id: str
    post_text: str
    posted_seconds_ago: float
    connection_tier: str  # high | medium | low
    is_followed: bool
    is_connection: bool
    in_crm: bool  # lead/contact in espocrm
    meta_data: dict = field(default_factory=dict)  # e.g. {"viral": True}


@dataclass
class EngagementPlan:
    action: str | None  # like | repost | comment | None (skip)
    score: float  # weighted opportunity score
    jitter_seconds: int  # how long to wait before acting
    comment_draft: str | None  # 3C comment if action==comment
    kill_switched: bool  # sentiment block
    reason: str


def _sentiment_kill(post_text: str) -> bool:
    """Semantic kill-switch — never auto-engage sensitive posts."""
    low = post_text.lower()
    return any(t in low for t in KILL_SWITCH_TERMS)


def score_candidate(c: EngagementCandidate, ryr_tier: str = "medium") -> EngagementPlan:
    """Score a target post → engagement plan (or skip)."""
    if _sentiment_kill(c.post_text):
        return EngagementPlan(None, 0.0, 0, None, True, "kill-switch: sensitive content")

    # base opportunity score
    s = 0.0
    if c.is_connection:
        s += 3.0
    if c.is_followed:
        s += 2.0
    if c.in_crm:
        s += 4.0  # leads/contacts are highest-value
    s += RYR_TIERS.get(ryr_tier, 1.0)

    # freshness decay — engagement in the first 90min counts most
    age_min = c.posted_seconds_ago / 60
    if age_min < 90:
        s += 4.0
    elif age_min < 360:
        s += 2.0
    elif age_min < 1440:
        s += 0.5

    # text richness — longer posts deserve comments, short ones get likes
    words = len(c.post_text.split())
    if words > 60:
        s += 2.0  # substantive → comment-worthy
    elif words < 15:
        s += 0.5  # short → like only

    if s < 4.0:
        return EngagementPlan(None, s, 0, None, False, f"below threshold ({s:.1f})")

    jitter = random.randint(*JITTER_RANGE)
    # pick action by score tier
    if s >= 8.0 and words > 40:
        return EngagementPlan("comment", s, jitter, None, False, "5x action: comment")
    if s >= 7.0:
        return EngagementPlan("repost", s, jitter, None, False, "3x action: repost")
    return EngagementPlan("like", s, jitter, None, False, "1x action: like")


GROWTH_KEYWORDS = {"founder", "startup", "saas", "bootstrap", "mvp", "run rate", "agency", "overhead", "revenue", "growth", "indie", "vc", "funding"}
TECH_KEYWORDS = {"serverless", "cloudflare", "workers", "edge", "d1", "r2", "vercel", "latency", "next.js", "docker", "k8s", "database", "engineer", "cto"}


def classify_vector(author_bio: str, post_text: str) -> tuple[str, str]:
    """Dual-vector routing: GROWTH_UNIT_ECONOMICS vs TECH_STACK."""
    text = (author_bio + " " + post_text).lower()
    g = sum(k in text for k in GROWTH_KEYWORDS)
    t = sum(k in text for k in TECH_KEYWORDS)
    if t > g:
        return (
            "TECH_STACK",
            "Critique the infra angle — cold layouts, edge-data sync limits, D1/R2 architecture, ultra-low latency configs. Code-adjacent peer tone.",
        )
    return (
        "GROWTH_UNIT_ECONOMICS",
        "Focus on the 14-day delivery frame and cost compression — serverless automation compressing 6-month roadmaps. No deep deployment jargon.",
    )


def build_3c_prompt(
    post_text: str,
    author_name: str,
    voice_hints: list[str],
    vector_override: str | None = None,
    pinned_media: dict | None = None,
) -> str:
    """Prompt for the DMR LLM to write a 3C comment — never generic.

    ``pinned_media`` is the ingest-provided pinned-media payload. No
    ingestor supplies one today (meta_data carries only source/actor/views),
    so callers pass nothing and the prompt forbids pinned-post references
    outright. The parameter exists so a future ingestor can opt in — the
    prompt then allows ONE accurate reference to the real pinned asset.
    """
    override = f"- VECTOR FOCUS: {vector_override}\n" if vector_override else ""
    pinned_block = ""
    if pinned_media:
        pinned_block = (
            f"- PINNED MEDIA: the ingest data shows the author has pinned media ({str(pinned_media)[:300]}). You may reference it once, accurately.\n"
        )
    return f"""Write a LinkedIn comment replying to {author_name}'s post. Rules:
{override}{pinned_block}- COMPLIMENT one specific point (quote or paraphrase it — prove you read it)
- CONTRIBUTION: add one net-new expert insight or a genuine question
- CONVERSATION: end with an open question inviting reply
- GROUNDING: refer ONLY to things actually present in the post text below.
  Do NOT invent statistics, percentages, durations, product names, studies,
  or personal experience ("in my experience", "studies show"). Never mention
  a pinned post or pinned media unless the PINNED MEDIA rule above applies.
  If you are unsure about a detail, ask a genuine question about something
  the post states instead of guessing.
- 15–45 words. Conversational, first-person. NO "Great post!", no filler,
  no emoji spam, no hashtags. Sound like a human colleague, not a bot.
- STYLE: short plain sentences. NEVER use em/en dashes ("—", "–"). NEVER
  open with "I love", "Love this", "Great point", "Spot on",
  "This resonates", "Well said". No jargon stacking — at most ONE
  technical term in the whole comment. Do not force the
  compliment+insight+question shape every time; a plain genuine question
  about a stated detail reads more human than a canned sandwich.
Author's brand voice: {voice_hints or "professional, technical"}
Post text:
---
{post_text[:1200]}
---
Comment:"""


async def queue_engagement(candidate: EngagementCandidate, db) -> dict:
    """Score + queue an engagement action (respecting daily caps)."""
    from sqlalchemy import select

    has_text = bool((candidate.post_text or "").strip())
    if has_text:
        q_ok, q_seo = post_quality_gate(candidate.post_text, candidate.platform)
        if not q_ok:
            return {"skipped": f"quality gate seo={q_seo} (min {min_engage_score()})"}

    plan = score_candidate(candidate)
    if plan.action is None:
        return {"skipped": plan.reason, "kill_switched": plan.kill_switched}
    # Textless posts (video/image-only) can't ground a genuine 3C comment —
    # cap them at like/repost so a generic draft never ships.
    if not has_text and plan.action == "comment":
        plan.action = "like"
        plan.reason += " (textless → like)"

    # per-platform daily cap check — count today's actions
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import func

    from app.models.engagement import EngagementAction

    day_ago = datetime.now(UTC) - timedelta(days=1)
    today = (
        await db.execute(
            select(func.count())
            .select_from(EngagementAction)
            .where(
                EngagementAction.platform == candidate.platform,
                EngagementAction.created_at > day_ago,
            )
        )
    ).scalar() or 0
    cap = {"linkedin": 30, "twitter": 60, "instagram": 40, "threads": 40, "facebook": 20, "tiktok": 30}.get(candidate.platform, 25)
    if today >= cap:
        return {"skipped": f"daily cap {cap} reached", "queued_for_tomorrow": True}

    # Meta hard-cap: max 5 comments/hour on facebook (anti-spam ceiling)
    if candidate.platform == "facebook" and plan.action == "comment":
        hour_ago = datetime.now(UTC) - timedelta(hours=1)
        this_hour = (
            await db.execute(
                select(func.count())
                .select_from(EngagementAction)
                .where(EngagementAction.platform == "facebook", EngagementAction.action == "comment", EngagementAction.created_at > hour_ago)
            )
        ).scalar() or 0
        if this_hour >= 5:
            return {"skipped": "fb hourly comment cap (5/h)"}

    # Defensive: a pre-drafted comment must be grounded in this post —
    # canned hooks and invented stats never reach the gate queue.
    if plan.comment_draft:
        from app.services.engagement_grounding import groundedness_check

        g_ok, g_reason = groundedness_check(
            plan.comment_draft,
            candidate.post_text or "",
            pinned_media=(candidate.meta_data or {}).get("pinned_media"),
        )
        if not g_ok:
            return {"skipped": f"ungrounded draft: {g_reason}"}

    # viral tiktok candidates surface as duet/stitch flags for the phone
    action_name = plan.action
    gated = plan.action in ("comment", "repost")
    if candidate.platform == "tiktok" and (candidate.meta_data or {}).get("viral"):
        action_name = "duet_flag"
        gated = True

    # 'like' is first-class and auto-dispatchable: a gated comment/repost
    # still earns a low-risk like on the same post (on platforms whose actor
    # supports it). Mass-liking is impossible — likes are capped per platform
    # per 24h via ENGAGE_LIKE_DAILY_CAP (default 15).
    want_like = action_name == "like" or (plan.action in ("comment", "repost") and candidate.platform in LIKE_PLATFORMS)
    like_ok = False
    if want_like:
        likes_today = (
            await db.execute(
                select(func.count())
                .select_from(EngagementAction)
                .where(
                    EngagementAction.platform == candidate.platform,
                    EngagementAction.action == "like",
                    EngagementAction.created_at > day_ago,
                )
            )
        ).scalar() or 0
        cap = like_daily_cap(candidate.platform)
        if likes_today < cap:
            like_ok = True
        elif action_name == "like":
            return {"skipped": f"like daily cap {cap} reached", "queued_for_tomorrow": True}

    row = EngagementAction(
        platform=candidate.platform,
        target_post_id=candidate.post_id,
        target_author=candidate.author_handle,
        action=action_name,
        score=plan.score,
        jitter_seconds=plan.jitter_seconds,
        comment_draft=plan.comment_draft,
        status="pending_human_gate" if gated else "pending",
    )
    db.add(row)
    like_queued = False
    if like_ok and action_name != "like":
        db.add(
            EngagementAction(
                platform=candidate.platform,
                target_post_id=candidate.post_id,
                target_author=candidate.author_handle,
                action="like",
                score=plan.score,
                jitter_seconds=plan.jitter_seconds,
                status="pending",
            )
        )
        like_queued = True
    await db.commit()
    out = {"queued": action_name, "score": plan.score, "needs_approval": gated}
    if like_queued:
        out["like_queued"] = True
    return out
