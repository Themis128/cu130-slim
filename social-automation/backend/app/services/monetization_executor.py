"""Monetization action executor — turns the daily report's action list into
real SCHEDULED posts.

Every action goes through the same production chain the UI's
``/generate-content`` uses: brand context + platform guide + structured
inference → plain-English rewrite → quality pipeline (SEO ≥ 90) → brand
compliance → branded/AI media via ComfyUI FLUX → Cloudflare Workers AI →
``persist_generated_image``.

Safety rails (owner rules):
- never schedule a post without media — falls back to a DRAFT with a note
- compliance score < 3/5 → DRAFT, not auto-scheduled
- idempotent per (report date, platform, instruction) via
  ``meta_data.monetization_action`` hash — reruns never double-schedule
- dead-night times (00:00–06:00 Athens) remap to the platform baseline;
  slot conflicts shift +30min (up to 3 hops)
- messaging-only platforms (whatsapp/messenger/viber) can't take posts and
  are skipped
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.content import Post, PostStatus, PostTarget
from app.models.social_account import SocialAccount
from app.models.user import Team
from app.services.content_sanitizer import sanitize_post_text
from app.services.monetization_report import MonetizationAction
from app.services.utm import _CTA_DEFAULT_URL, _CTA_LINES_AUDIT, _CTA_LINES_PRICING, _CTA_URL_BY_PLATFORM, _cta_line

logger = logging.getLogger(__name__)

settings = get_settings()

_ATHENS = ZoneInfo("Europe/Athens")
_MIN_COMPLIANCE = 3.0  # 5-point brand_compliance scale
_MAX_ACTIONS_PER_RUN = 4
_MAX_SLOT_HOPS = 3

# Platforms with no post-publish path — report only.
_NON_POSTING = {"whatsapp", "messenger", "viber"}

# Platforms whose only accepted media is video — the image pipeline can't
# satisfy them, so actions land as drafts instead of scheduling a post that
# would fail publish validation.
_VIDEO_ONLY = {"tiktok", "youtube", "snapchat"}
# Per-platform daily post caps (Athens calendar day, per account). TikTok's
# spam_risk_too_many_posts = the creator hit the daily API post cap
# (typically ~15/day but varies per creator and is shared across ALL API
# clients — a new/low-trust account trips it far earlier; observed
# 2026-12-03: 3 rejects in one morning). Behaviourally, bursts also read as
# spam to the ranking system regardless of the hard cap. Conservative
# default 2/day, env-overridable.
_PLATFORM_DAILY_CAP: dict[str, int] = {
    "tiktok": int(os.environ.get("TIKTOK_DAILY_POST_CAP", "2")),
}

_PLATFORM_ALIASES = {"x": "twitter"}


def _platform_focus() -> set[str]:
    """POSTING_PLATFORM_FOCUS allowlist (empty = unrestricted)."""
    raw = (settings.POSTING_PLATFORM_FOCUS or "").strip()
    if not raw:
        return set()
    return {_PLATFORM_ALIASES.get(p.strip().lower(), p.strip().lower()) for p in raw.split(",") if p.strip()}


# Baseline posting windows (Athens) when an action lacks a sane time, and the
# dead-night remap target. Conservative B2B defaults.
_PLATFORM_BASELINE: dict[str, str] = {
    "linkedin": "09:30",
    "facebook": "12:00",
    "instagram": "19:00",
    "threads": "18:00",
    "twitter": "17:00",
    "tiktok": "20:00",
    "telegram": "10:00",
}


def _action_hash(report_date: str, action: MonetizationAction) -> str:
    raw = f"{report_date}|{action.platform}|{action.instruction.strip().lower()}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


_MEDIA_STRIP_RE = re.compile(r"https?://\S+|#\w+|@[A-Za-z0-9_]+|urn:li:\S+")


def _media_subject(content: str, *, max_chars: int = 300) -> str:
    """Derive a visual-prompt subject from generated post copy.

    Strips links, hashtags, mentions and URN markup, then keeps the opening
    copy — the hook carries the topic. Returns "" when nothing usable
    remains so callers can fall back to the action instruction."""
    cleaned = _MEDIA_STRIP_RE.sub(" ", content or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_chars].strip()


async def _resolve_account(db: AsyncSession, team_id: uuid.UUID, platform: str, instruction: str) -> SocialAccount | None:
    accounts = (
        (
            await db.execute(
                select(SocialAccount).where(
                    SocialAccount.team_id == team_id,
                    SocialAccount.platform == platform,
                    SocialAccount.status == "active",
                )
            )
        )
        .scalars()
        .all()
    )
    if not accounts:
        return None
    if len(accounts) == 1:
        return accounts[0]
    low = instruction.lower()
    corporate = any(k in low for k in ("company page", "corporate", "brand", "audit", "cloudless"))
    if platform == "linkedin":
        # org page for corporate pushes, personal profile for founder voice
        org = [a for a in accounts if a.account_type in ("organization", "page")]
        personal = [a for a in accounts if a.account_type == "person"]
        pick = org if corporate else personal
        return (pick or accounts)[0]
    if platform == "facebook":
        # personal profile is the Stars-growth surface; the page takes
        # brand/corporate content
        page = [a for a in accounts if a.account_type == "page"]
        personal = [a for a in accounts if a.account_type in ("person", "user")]
        pick = page if corporate else personal
        return (pick or accounts)[0]
    if platform == "instagram":
        # business_login (graph.instagram.com) is the canonical publish lane —
        # fb_onboarding rows publish via a Page-linked token that dies with
        # Graph #10 whenever the Page↔IG business link breaks (known Meta
        # bug). Prefer it whenever present so autonomous posts never land on
        # the broken lane; instagram_lane_guard remains the heal for rows
        # already targeted at fb_onboarding.
        business_login = [a for a in accounts if (getattr(a, "meta_data", None) or {}).get("login_type") == "business_login"]
        if business_login:
            return business_login[0]
    # Owner directive (2026-12-09): personal profiles stay personal — business
    # automation must never land on a personal account when a business one
    # exists. Applies to every platform without a bespoke rule above
    # (threads, tiktok, x, bluesky, ...).
    business = [a for a in accounts if getattr(a, "is_business", False)]
    if business:
        return business[0]
    return accounts[0]


def _resolve_slot(
    action: MonetizationAction,
    now_utc: datetime,
    learned_hours: dict[str, int] | None = None,
    target_date: date | None = None,
) -> datetime:
    """Action's Athens HH:MM → next UTC occurrence; dead-night → baseline.

    When the action has no time, prefer the insights engine's learned best
    hour (shrunk-bucket winner, min n=3) over the static baseline.
    ``target_date`` pins the slot to a specific Athens day (the strategy
    brief's "tomorrow's playbook"); None keeps next-occurrence semantics."""
    hhmm = action.time_athens
    if not hhmm and learned_hours and action.platform in learned_hours:
        hhmm = f"{learned_hours[action.platform]:02d}:00"
    hhmm = hhmm or _PLATFORM_BASELINE.get(action.platform, "10:00")
    try:
        hour, minute = (int(x) for x in hhmm.split(":"))
    except ValueError:
        hour, minute = (int(x) for x in _PLATFORM_BASELINE.get(action.platform, "10:00").split(":"))
    if not (0 <= hour <= 23 and 0 <= minute <= 59) or hour < 7:
        hour, minute = (int(x) for x in _PLATFORM_BASELINE.get(action.platform, "10:00").split(":"))
    base = now_utc.astimezone(_ATHENS)
    if target_date:
        base = base.replace(year=target_date.year, month=target_date.month, day=target_date.day)
    local = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if local.astimezone(UTC) <= now_utc + timedelta(minutes=10):
        local += timedelta(days=1)  # too soon / already passed → tomorrow
    return local.astimezone(UTC)


async def _slot_taken(db: AsyncSession, team_id: uuid.UUID, account_id: uuid.UUID, when: datetime) -> bool:
    return bool(
        (
            await db.execute(
                select(Post.id)
                .join(PostTarget, PostTarget.post_id == Post.id)
                .where(
                    Post.team_id == team_id,
                    Post.status == PostStatus.SCHEDULED,
                    PostTarget.social_account_id == account_id,
                    Post.scheduled_at >= when - timedelta(minutes=30),
                    Post.scheduled_at <= when + timedelta(minutes=30),
                )
            )
        ).first()
    )


def _stamp_utm(url: str, platform: str, campaign: str = "social-post") -> str:
    if "utm_source=" in url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}utm_source={platform}&utm_medium=organic_social&utm_campaign={campaign}"


def _ensure_funnel_cta(content: str, platform: str, campaign: str = "social-post") -> str:
    """Every post must land followers on a UTM-tagged capture surface —
    the CRM-loop rule (audit showed 55 posts → 6 CTAs → 1 tagged)."""
    if "utm_source=" in content:
        return content
    m = re.search(r"https?://(?:www\.)?(?:social\.)?cloudless\.gr[^\s)\]]*", content)
    if m:
        return content.replace(m.group(0), _stamp_utm(m.group(0), platform, campaign))
    raw = _CTA_URL_BY_PLATFORM.get(platform, _CTA_DEFAULT_URL)
    url = _stamp_utm(raw, platform, campaign)
    return f"{content.rstrip()}\n\n{_cta_line(raw, content)}: {url}"


# Distinctive terms: a single hit is a legitimate topical signal.
_BRAND_STRONG_TERMS = (
    "cloudless",
    "server",
    "servers",
    "hosting",
    "infra",
    "devops",
    "automation",
    "saas",
    "software",
    "website",
    "webinar",
    "seo",
    "marketing",
    "social media",
    "agency",
    "audit",
    "consultation",
    "self-host",
    "selfhost",
    "startup",
    "greece",
    "greek",
    "athens",
    "smb",
    "ecommerce",
    "crm",
    "llm",
    "agentic",
    "chatbot",
    "ai agent",
    "ai agents",
    "ai-agent",
    "ai-agents",
    "p95",
    "latency",
    "uptime",
    "benchmark",
    "deploy",
    "docker",
    "kubernetes",
    "k8s",
    "github",
    "ci/cd",
    "python",
    "typescript",
    "celery",
    "redis",
    "postgres",
    "observability",
    "open source",
)
# Ambiguous terms: generic English words that only signal the brand in
# technical context — a lone hit proves nothing ("Build your winter
# wardrobe" is retail copy, not engineering). They count only when
# corroborated by a second distinct signal (devin-review #3215).
_BRAND_WEAK_TERMS = (
    "cloud",
    "digital",
    "costs",
    "api",
    "ai",
    "app",
    "apps",
    "pipeline",
    "worker",
    "queue",
    "cache",
    "migration",
    "rollback",
    "hotfix",
    "refactor",
    "coverage",
    "release",
    "merge",
    "build",
)
_BRAND_TOPIC_TERMS = _BRAND_STRONG_TERMS + _BRAND_WEAK_TERMS
_URL_STRIP_RE = re.compile(r"https?://\S+|www\.\S+|\b(?:[a-z0-9-]+\.)*cloudless\.gr\S*")
# the appended funnel CTA is "<pool label>: url" as the last paragraph —
# it must not supply the topical signal (finding: audit CTA let off-topic
# through). Match ONLY the deterministic pool labels, not arbitrary prose:
# generated copy can legitimately close with its own "label: <link>"
# paragraph, and stripping that drops real topical terms (devin-review #3215).
_CTA_LABELS_RE = "|".join(re.escape(lbl) for lbl in sorted(set(_CTA_LINES_AUDIT) | set(_CTA_LINES_PRICING), key=len, reverse=True))
_CTA_TAIL_RE = re.compile(
    r"(?:\A|\n\n)(?:" + _CTA_LABELS_RE + r":\s*https?://\S+"
    # model-written funnel CTAs don't come from the pool: a final
    # "label: <url>" paragraph whose URL points at a KNOWN FUNNEL
    # destination (consultation/contact/pricing/links) is a CTA tail,
    # not signal — resource links keep their topical terms.
    # \A alternative: a CTA-only post (empty body + append) strips to "".
    r"|[^\n]{1,140}?:\s*https?://\S*cloudless\.gr\S*"
    r"(?:consultation|contact|pricing|links)\S*)\s*$"
)


def _on_brand_copy(content: str, brand_dict: dict | None) -> bool:
    """True when the generated copy carries at least one topical signal for
    what Cloudless actually posts about. Guards the strategy-brief lane
    against off-brand hallucinations (2026-12-02: an @alo wardrobe-sale
    spam post reached render dispatch and burned 8 infra retries) — the
    appended funnel CTA alone must not count as a signal."""
    text = _URL_STRIP_RE.sub(" ", _CTA_TAIL_RE.sub("", content)).lower()
    terms = set(_BRAND_TOPIC_TERMS)
    for tok in re.split(r"[^a-z0-9]+", (brand_dict or {}).get("name", "").lower()):
        if len(tok) >= 4:
            terms.add(tok)
    # brand-name tokens (outside both lists) count as strong signals
    strong = sorted(
        (set(terms) & set(_BRAND_STRONG_TERMS)) | (set(terms) - set(_BRAND_TOPIC_TERMS)),
        key=len,
        reverse=True,
    )
    weak = sorted(set(terms) & set(_BRAND_WEAK_TERMS), key=len, reverse=True)
    strong_hits = set()
    weak_hits = set()
    if strong:
        pat = re.compile(r"\b(?:" + "|".join(re.escape(t) for t in strong) + r")\b")
        strong_hits = set(pat.findall(text))
    if weak:
        patw = re.compile(r"\b(?:" + "|".join(re.escape(t) for t in weak) + r")\b")
        weak_hits = set(patw.findall(text))
    if strong_hits:
        return True
    # weak terms only count when corroborated by a second distinct signal
    return len(weak_hits) >= 2


async def _generate_copy(
    db: AsyncSession,
    team: Team,
    action: MonetizationAction,
    brand_ctx: str,
    campaign: str = "social-post",
) -> tuple[str, list[str], dict | None]:
    """Full production chain — same services as /api/v1/ai/generate-content."""
    from app.services.content_guides import CONTENT_SCHEMA, HASHTAG_RULES, PLATFORM_GUIDES
    from app.services.content_sanitizer import APPROVED_CLAIMS
    from app.services.inference import call_inference
    from app.services.plain_english import PLAIN_ENGLISH_RULES, SOFIA_POST_SPEC, rewrite_plain_english
    from app.services.quality_pipeline import apply_quality_pipeline

    guide = PLATFORM_GUIDES.get(action.platform, PLATFORM_GUIDES["linkedin"])
    brand_section = f"\n\nBRAND CONTEXT:\n{brand_ctx}\n" if brand_ctx else ""
    claims = ", ".join(APPROVED_CLAIMS)

    # Trend-driven media rule: cite a live niche-filtered signal when one
    # exists — never fabricated, never forced (empty when the feed has no
    # qualified signal or is unreachable).
    from app.services.trend_context import trend_line

    prompt = f"""Write a {action.platform} post based on this instruction: "{action.instruction}"
{trend_line(action.platform)}
{brand_section}
Platform guidelines: {guide}
Tone: professional
Length: medium
Include hashtags: true
Include emojis: true

{PLAIN_ENGLISH_RULES}
{SOFIA_POST_SPEC}

CLAIMS RULE (hard gate — the publish path refuses violators):
- Every specific number (percent, money, duration, counts, statistics) must
  be a documented real outcome. Approved canon: {claims}.
- If the instruction or brand context carries other numbers, drop them —
  never echo an undocumented statistic. Write around it with qualitative
  language instead.
- Anonymous client stories carrying numbers ("a founder saved €X") are
  banned.

{HASHTAG_RULES}

Return JSON with: content, hashtags (array), suggested_media (string or null)"""

    result = await call_inference(
        prompt,
        provider_name="dmr",
        db=db,
        team_id=team.id,
        schema=CONTENT_SCHEMA,
        platform=action.platform,
    )
    content = await rewrite_plain_english(
        result.get("content", ""),
        provider_name="dmr",
        db=db,
        team_id=team.id,
        context=f"{action.platform} post",
    )
    quality = await apply_quality_pipeline(
        content=content,
        platform=action.platform,
        hashtags=result.get("hashtags", []),
        db=db,
        team_id=team.id,
        provider_name="dmr",
        target_score=90,
        max_iterations=2,
        topic=action.instruction,
    )
    return (
        _ensure_funnel_cta(quality.content, action.platform, campaign),
        quality.hashtags,
        getattr(quality, "seo_score", None),
    )


async def _generate_media(
    db: AsyncSession,
    team: Team,
    user_id,
    action: MonetizationAction,
    content: str = "",
) -> uuid.UUID | None:
    """Branded image for the post — ComfyUI FLUX → Cloudflare Workers AI →
    brand banner (PIL, always succeeds). Returns a MediaAsset id or None.

    The visual subject comes from the GENERATED COPY, not the raw action
    instruction: the instruction carries the playbook envelope
    ("LinkedIn - 08:00 - text - …") and meta-directives ("replicate the
    format of your top post"), which produced an off-topic "LinkedIn
    marketing" slide on a pricing post (2026-11-06 incident)."""
    from app.services.media_ai import expand_visual_prompt
    from app.services.media_storage import persist_generated_image
    from app.services.trend_context import top_relevant_signal

    subject = _media_subject(content) or action.instruction
    signal = top_relevant_signal()
    media_instruction = f"{subject} — visual theme may draw on the live trend signal: {signal}" if signal else subject
    prompt = await expand_visual_prompt(media_instruction, media_type="image")

    png: bytes | None = None
    try:  # local GPU first
        from app.services.comfyui_image import generate_image as comfyui_generate_image
        from app.services.gpu_arbiter import media_gpu_lock

        async with media_gpu_lock():
            png, _meta = await comfyui_generate_image(prompt=prompt, steps=6)
    except Exception as exc:  # noqa: BLE001
        logger.info("comfyui image gen failed: %s", str(exc)[:120])

    if png is None:
        try:  # Cloudflare free-tier fallback
            from app.services.inference import _call_workers_ai_image

            result = await _call_workers_ai_image(prompt, "@cf/black-forest-labs/flux-1-schnell")
            b64 = result.get("image_base64")
            if b64:
                png = base64.b64decode(b64)
        except Exception as exc:  # noqa: BLE001
            logger.info("cf image gen failed: %s", str(exc)[:120])

    # ── Image-text QA: diffusion models cannot spell — a garbled caption
    # banner in the pixels is a broken asset (2026-10-28 LinkedIn example).
    # Fail closed: garbled OR unverified (vision/LanguageTool down — the
    # 2026-11-02 "hinkesty/inenesity" ship-through) triggers one no-text
    # retry, then drops to the PIL brand banner whose text is always
    # correctly spelled. Only a verified-clean image is kept.
    if png is not None:
        from app.services.image_text_guard import check_image_text

        text_qa = await check_image_text(png)
        if text_qa.get("garbled") or not text_qa.get("checked"):
            logger.warning(
                "in-image text QA failed (garbled=%s checked=%s tokens=%s) — one no-text retry",
                text_qa.get("garbled"),
                text_qa.get("checked"),
                text_qa.get("tokens"),
            )
            retry_png: bytes | None = None
            try:
                from app.services.comfyui_image import generate_image as comfyui_generate_image
                from app.services.gpu_arbiter import media_gpu_lock
                from app.services.infographic_renderer import sanitize_prompt_for_background

                async with media_gpu_lock():
                    retry_png, _meta = await comfyui_generate_image(prompt=sanitize_prompt_for_background(prompt), steps=6)
            except Exception as exc:  # noqa: BLE001
                logger.info("no-text retry gen failed: %s", str(exc)[:120])
            if retry_png is not None:
                retry_qa = await check_image_text(retry_png)
                if retry_qa.get("checked") and not retry_qa.get("garbled"):
                    png, text_qa = retry_png, retry_qa
                else:
                    png = None  # garbled/unverified twice → brand banner below
            else:
                png = None

    # ── Headline overlay: a verified-clean AI background is text-free by
    # design — composite the post's headline via PIL so the shipped media
    # carries correctly-spelled text (same render_infographic path as
    # /api/v1/media/generate's infographic branch). Failure keeps the
    # clean background — better text-free than garbled.
    if png is not None:
        try:
            from app.services.infographic_renderer import (
                generate_infographic_content,
                render_infographic,
            )

            infographic_content = await generate_infographic_content(subject or action.instruction)
            png = render_infographic(infographic_content, png)
        except Exception as exc:  # noqa: BLE001
            logger.warning("infographic overlay failed — keeping clean background: %s", str(exc)[:120])

    if png is None:
        try:  # deterministic brand banner — never leaves a post media-less
            from app.services.brand_assets import generate_og_image
            from app.services.spellcheck import auto_correct, preprocess_for_render

            # The subject text goes straight onto the image — gate it
            # through LanguageTool + PIL-safe preprocessing first.
            tagline = preprocess_for_render(await auto_correct(subject or action.instruction))
            png = generate_og_image("cloudless.gr", tagline=tagline[:80])
        except Exception as exc:  # noqa: BLE001
            logger.warning("brand banner gen failed: %s", str(exc)[:120])
            return None

    asset = await persist_generated_image(
        db,
        team_id=team.id,
        user_id=user_id,
        image_bytes=png,
        prompt=prompt,
        source="monetization-report",
    )
    return asset.id if asset else None


async def _posts_toward_daily_cap(db: AsyncSession, team_id: uuid.UUID, account_id: uuid.UUID, when: datetime) -> int:
    """Posts already occupying the same Athens calendar day for this account —
    SCHEDULED plus DRAFT (drafts with a pending render become scheduled)."""
    athens_day = when.astimezone(_ATHENS).date()
    start = datetime(athens_day.year, athens_day.month, athens_day.day, tzinfo=_ATHENS).astimezone(UTC)
    end = start + timedelta(days=1)
    return int(
        await db.scalar(
            select(func.count(Post.id))
            .join(PostTarget, PostTarget.post_id == Post.id)
            .where(
                Post.team_id == team_id,
                Post.status.in_([PostStatus.SCHEDULED, PostStatus.DRAFT]),
                PostTarget.social_account_id == account_id,
                Post.scheduled_at >= start,
                Post.scheduled_at < end,
            )
        )
        or 0
    )


async def schedule_report_actions(
    db: AsyncSession,
    team: Team,
    actions: list[MonetizationAction],
    report_date: str,
    learned_hours: dict[str, int] | None = None,
    *,
    source: str = "monetization-report",
    dedup_field: str = "monetization_action",
    max_actions: int = _MAX_ACTIONS_PER_RUN,
    target_date: date | None = None,
) -> list[dict[str, Any]]:
    """Materialise report actions as SCHEDULED posts. Returns a per-action
    result list for the report email. Idempotent per report date.

    ``learned_hours``: platform → Athens hour from the insights engine's
    shrunk-bucket best-window analysis; used when an action has no time.
    ``source``/``dedup_field`` tag the created posts and drive the rerun
    dedup, so the monetization report and the strategy brief share the
    executor without colliding. ``target_date`` pins slots to a specific
    Athens day (the strategy brief's "tomorrow"); None = next occurrence."""
    from app.models.user import User

    results: list[dict[str, Any]] = []
    now = datetime.now(UTC)
    focus = _platform_focus()
    owner = (await db.execute(select(User).where(User.id == team.owner_id))).scalars().first()

    from app.services.brand_compliance import load_brand_context, score_brand_compliance

    brand_dict, voice_dict, brand_ctx = await load_brand_context(db, team.id)

    for action in actions[:max_actions]:
        platform = action.platform
        entry: dict[str, Any] = {
            "platform": platform,
            "instruction": action.instruction,
            "status": "pending",
        }
        if platform in _NON_POSTING:
            entry.update(status="skipped", reason="messaging-only platform")
            results.append(entry)
            continue
        canon = _PLATFORM_ALIASES.get(str(platform).lower(), str(platform).lower())
        if focus and canon not in focus:
            entry.update(status="skipped", reason="outside POSTING_PLATFORM_FOCUS")
            results.append(entry)
            continue

        account = await _resolve_account(db, team.id, platform, action.instruction)
        if not account:
            entry.update(status="skipped", reason="no active account")
            results.append(entry)
            continue

        ahash = _action_hash(report_date, action)
        existing = await db.scalar(
            select(func.count(Post.id)).where(
                Post.team_id == team.id,
                Post.meta_data[dedup_field].astext == ahash,
            )
        )
        if existing:
            entry.update(status="skipped", reason="already scheduled", scheduled_at=None)
            results.append(entry)
            continue

        when = _resolve_slot(action, now, learned_hours, target_date)
        for _ in range(_MAX_SLOT_HOPS):
            if not await _slot_taken(db, team.id, account.id, when):
                break
            when += timedelta(minutes=30)
        entry["scheduled_at"] = when.astimezone(_ATHENS).strftime("%Y-%m-%d %H:%M %Z")

        cap = _PLATFORM_DAILY_CAP.get(canon)
        if cap is not None:
            taken = await _posts_toward_daily_cap(db, team.id, account.id, when)
            same_run = sum(
                1
                for r in results
                if r.get("platform") == platform
                and r.get("status") in {"scheduled", "drafted", "pending"}
                and r.get("scheduled_at", "")[:10] == entry["scheduled_at"][:10]
            )
            if taken + same_run >= cap:
                entry.update(
                    status="skipped",
                    reason=f"{canon} daily cap ({cap}/day — TikTok spam_risk_too_many_posts guard)",
                    scheduled_at=None,
                )
                results.append(entry)
                continue

        try:
            content, hashtags, seo = await _generate_copy(db, team, action, brand_ctx, campaign=source)
        except Exception as exc:  # noqa: BLE001
            logger.warning("action copy gen failed: %s", str(exc)[:160])
            entry.update(status="failed", reason=f"content generation: {str(exc)[:100]}")
            results.append(entry)
            continue
        if not content.strip():
            entry.update(status="failed", reason="empty generated copy")
            results.append(entry)
            continue
        if not _on_brand_copy(content, brand_dict):
            entry.update(
                status="skipped",
                reason="off-brand generated copy — no brand/topic signal",
            )
            results.append(entry)
            continue

        video_only = action.format in {"video", "reel"} or platform in _VIDEO_ONLY
        media_id = None
        pending_video_task: str | None = None
        video_pipeline: str | None = None
        if video_only:
            # TikTok company-voice video goes through the branded slideshow
            # pipeline (PIL + ffmpeg, zero GPU, ~1 min, vertical 9:16, ≥60s) —
            # the LinkedIn-proven path: corporate angles + real numbers with
            # cloudless.gr branding baked into every frame. ComfyUI Wan2.2
            # stays the pipeline for the other video platforms.
            use_branded = platform == "tiktok"
            try:
                prompt = _media_subject(content) or action.instruction
                if use_branded:
                    from app.worker.tasks.media import generate_branded_video_asset_task

                    res = generate_branded_video_asset_task.delay(  # type: ignore[union-attr]
                        str(team.id),
                        str(owner.id) if owner else "",
                        prompt,
                        {"platform": "tiktok", "content": content[:2500]},
                    )
                    video_pipeline = "branded-slideshow"
                else:
                    from app.worker.tasks.media import generate_video_asset_task

                    res = generate_video_asset_task.delay(  # type: ignore[union-attr]
                        str(team.id),
                        str(owner.id) if owner else "",
                        prompt,
                        {"model": "wan22"},
                    )
                    video_pipeline = "comfyui-wan22"
                pending_video_task = res.id
                entry["reason"] = "video render dispatched — schedules when the asset lands"
            except Exception as exc:  # noqa: BLE001
                logger.warning("video dispatch failed for %s: %s", platform, str(exc)[:120])
                entry["reason"] = f"video dispatch failed: {str(exc)[:80]} — left as draft"
        else:
            media_id = await _generate_media(db, team, owner.id if owner else None, action, content=content)
            if not media_id:
                entry["reason"] = "media generation failed — left as draft"
        status = PostStatus.SCHEDULED if media_id else PostStatus.DRAFT

        if status == PostStatus.SCHEDULED and brand_dict:
            try:
                comp = await score_brand_compliance(
                    content=content,
                    brand=brand_dict,
                    voice=voice_dict,
                    platform=platform,
                    db=db,
                    team_id=team.id,
                )
                if (comp.get("score") or 0) < _MIN_COMPLIANCE:
                    status = PostStatus.DRAFT
                    entry["reason"] = f"brand compliance {comp.get('score')}/5 — left as draft"
            except Exception as exc:  # noqa: BLE001
                logger.info("compliance scoring skipped: %s", str(exc)[:120])

        platform_specific: dict[str, Any] = {}
        if action.format == "story" and platform == "instagram":
            platform_specific["instagram"] = {"format": "story"}
        elif action.format == "reel" and platform == "facebook":
            platform_specific["facebook"] = {"format": "reel"}

        post = Post(
            team_id=team.id,
            user_id=owner.id if owner else None,
            content_text=sanitize_post_text(content),
            hashtags=hashtags,
            media_ids=[media_id] if media_id else [],
            platform_specific=platform_specific or None,
            status=status,
            scheduled_at=when if status == PostStatus.SCHEDULED else None,
            meta_data={
                **(action.extra_meta or {}),
                "source": source,
                dedup_field: ahash,
                "report_date": report_date,
                "instruction": action.instruction,
                "seo_score": seo,
                **({"video_pipeline": video_pipeline} if video_pipeline else {}),
                **({"pending_video_task": pending_video_task} if pending_video_task else {}),
            },
        )
        db.add(post)
        await db.flush()
        db.add(PostTarget(post_id=post.id, social_account_id=account.id))
        await db.commit()

        entry["status"] = "scheduled" if status == PostStatus.SCHEDULED else "drafted"
        entry["post_id"] = str(post.id)
        entry["account"] = f"@{account.username}" if account.username else account.account_id[:12]
        results.append(entry)

    return results
