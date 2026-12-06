import asyncio
import base64
import json
import logging
import os
import re
import uuid
from dataclasses import asdict
from datetime import UTC, datetime

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import get_current_user
from app.api.deps import TeamId, check_quota
from app.core.config import get_settings
from app.core.limiter import limiter
from app.db.session import get_db
from app.models.content import MediaAsset, Post, PostStatus, PostTarget
from app.models.social_account import SocialAccount
from app.models.user import Team, User
from app.models.workflow import GeneratedWorkflow, PromptTemplate
from app.services import chroma_client, seo
from app.services.cf_models import CF_TEXT_FREE, CF_TXT2IMG_FREE, CONTENT_WORKFLOW_CONFIGS
from app.services.inference import (
    STT_MODELS,
    _call_cf_image_pipeline,
    _call_nvidia_flux,
    _call_nvidia_flux_dev,
    _call_nvidia_flux_pipeline,
    call_inference,
    retrieve_workers_ai_batch,
    submit_workers_ai_batch,
    transcribe_workers_ai,
)
from app.services.media_storage import persist_generated_image
from app.services.plain_english import check_plain_english, sofia_nlp_score
from app.worker.celery_app import celery_app
from app.worker.tasks.publishing import process_publish_queue, publish_post_now

logger = logging.getLogger(__name__)
router = APIRouter()
settings = get_settings()


class CarouselSlide(BaseModel):
    title: str
    body: str
    highlight: str | None = None
    slide_type: str = "content"  # cover | content | stat | cta


class GenerateCarouselRequest(BaseModel):
    topic: str
    num_slides: int = 6
    platform: str = "linkedin"
    tone: str = "professional"
    include_cta: bool = True
    provider: str = "dmr"
    model: str | None = None


class GenerateCarouselResponse(BaseModel):
    slides: list[CarouselSlide]
    suggested_caption: str
    hashtags: list[str]
    seo_score: dict | None = None
    nlp_report: dict | None = None


class GenerateContentRequest(BaseModel):
    prompt: str
    platform: str
    tone: str = "professional"
    length: str = "medium"
    include_hashtags: bool = True
    include_emojis: bool = True
    provider: str = "dmr"  # DMR primary (local, free); CF Workers AI fallback
    model: str | None = None
    template_id: uuid.UUID | None = None
    pillar: str | None = None  # pillar UUID or name; "auto" = the pillar posted least in 14d
    web_search: bool = False  # ground the post in live web results via self-hosted SearXNG


class GenerateContentResponse(BaseModel):
    content: str
    hashtags: list[str]
    suggested_media: str | None = None
    subject: str | None = None  # populated for platform="email" (EMAIL_SCHEMA)
    warnings: list[str] | None = None  # e.g. numbers the model invented
    brand_compliance: dict | None = None
    seo_score: dict | None = None
    nlp_report: dict | None = None
    quality: dict | None = None
    pillar_id: str | None = None  # resolved pillar — persist as Post.pillar_id
    pillar_name: str | None = None
    web_sources: list[dict] | None = None  # SearXNG results used for grounding when web_search=true


class SuggestHashtagsRequest(BaseModel):
    content: str
    platform: str
    max_hashtags: int = 10
    # Frontend historically sent `count`; accept either.
    count: int | None = None

    def resolved_max(self) -> int:
        return self.count if self.count is not None else self.max_hashtags


class SuggestHashtagsResponse(BaseModel):
    hashtags: list[str]


class HashtagTier(BaseModel):
    """A single hashtag with its tier classification."""

    tag: str
    tier: str  # safe, rising, niche
    estimated_reach: str  # broad, mid, low


class SuggestHashtagsTieredResponse(BaseModel):
    """Three-tier hashtag strategy response (safe/rising/niche)."""

    hashtags: list[str]  # flat list for backwards compatibility
    tiers: dict[str, list[HashtagTier]]  # {"safe": [...], "rising": [...], "niche": [...]}
    strategy: str  # description of the strategy used


class BestTimeRequest(BaseModel):
    account_id: uuid.UUID


class BestTimeResponse(BaseModel):
    best_times: list[dict]
    source: str = "defaults"  # "analytics" when derived from published-post history
    posts_analyzed: int = 0


class ImproveContentRequest(BaseModel):
    content: str
    platform: str
    goal: str = "engagement"
    # Frontend historically sent `instruction`; accept either.
    instruction: str | None = None

    def resolved_goal(self) -> str:
        return self.instruction or self.goal


class ImproveContentResponse(BaseModel):
    improved_content: str
    changes: list[str]
    seo_score: dict | None = None
    nlp_report: dict | None = None
    quality: dict | None = None


class GenerateWorkflowRequest(BaseModel):
    prompt: str
    template_id: uuid.UUID | None = None


class GenerateWorkflowResponse(BaseModel):
    n8n_workflow_json: dict
    variables_used: dict
    template_id: uuid.UUID | None


async def call_ollama(prompt: str, model: str | None = None, schema: dict | None = None) -> dict:
    """Backwards-compatible shim — delegates to DMR (local Docker Model Runner)."""
    return await call_inference(prompt, provider_name="dmr", schema=schema, model_override=model)


class TranscribeResponse(BaseModel):
    text: str
    language: str | None = None
    duration: float | None = None
    detections: dict | None = None  # any extra fields the model returned


# Workers AI rejects request bodies over ~25 MB; keep a conservative cap so the
# frontend recorder (WAV, 16 kHz mono) can never exceed it.
MAX_AUDIO_SIZE_BYTES = 10 * 1024 * 1024


@router.post("/transcribe", response_model=TranscribeResponse)
@limiter.limit("10/minute")
async def transcribe_audio(
    request: Request,
    file: UploadFile = File(..., description="Audio upload (WAV, MP3, M4A, OGG…)"),
    model: str | None = Form(None, description="Workers AI STT model id, e.g. @cf/openai/whisper"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Transcribe a speech audio clip using a Cloudflare Workers AI STT model."""
    if model in STT_MODELS:
        model = STT_MODELS[model]
    if not model:
        model = STT_MODELS["whisper"]

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty audio file")
    if len(content) > MAX_AUDIO_SIZE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Audio file too large ({len(content)} bytes). Max is {MAX_AUDIO_SIZE_BYTES} bytes — trim or compress it.",
        )

    try:
        result = await transcribe_workers_ai(
            content,
            file.content_type or "application/octet-stream",
            model=model,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Transcription error: {exc}")

    if not result.get("text"):
        raise HTTPException(
            status_code=422,
            detail="Model returned empty transcription — no speech detected. Try clearer audio or another model.",
        )

    extra = {k: v for k, v in result.items() if k not in ("text", "language", "detected_language", "speech_language", "duration", "duration_seconds")}
    return TranscribeResponse(
        text=result["text"],
        language=result.get("language") or result.get("detected_language") or result.get("speech_language"),
        duration=result.get("duration") or result.get("duration_seconds"),
        detections=extra or None,
    )


# ---------------------------------------------------------------------------
# Workers AI Batch Inference
# ---------------------------------------------------------------------------


class BatchInferenceItem(BaseModel):
    """A single request inside a batch — model-specific payload fields plus an
    optional ``external_reference`` echoed back in the batch response."""

    external_reference: str | None = None

    model_config = {"extra": "allow"}  # allow arbitrary model-specific inputs


class BatchInferenceSubmitRequest(BaseModel):
    model: str  # Workers AI model id, e.g. @cf/baai/bge-m3
    requests: list[BatchInferenceItem]


class BatchInferenceRetrieveRequest(BaseModel):
    model: str
    request_id: str


class BatchInferenceSubmitResponse(BaseModel):
    request_id: str | None
    status: str
    model: str


@router.post("/workers-ai/batch", response_model=BatchInferenceSubmitResponse)
async def submit_batch_inference(
    payload: BatchInferenceSubmitRequest,
    current_user: User = Depends(get_current_user),
):
    """Queue a batch of inference requests against a Cloudflare Workers AI model.

    Returns a ``request_id`` — poll ``POST /ai/workers-ai/batch/retrieve`` with it
    to fetch the results once processing completes.
    """
    items = [{k: v for k, v in item.model_dump(exclude_none=True).items()} for item in payload.requests]
    try:
        result = await submit_workers_ai_batch(payload.model, items)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Batch submission error: {exc}")
    return BatchInferenceSubmitResponse(**result)


@router.post("/workers-ai/batch/retrieve")
async def retrieve_batch_inference(
    payload: BatchInferenceRetrieveRequest,
    current_user: User = Depends(get_current_user),
):
    """Retrieve (or poll) the results of a previously submitted batch request."""
    try:
        return await retrieve_workers_ai_batch(payload.model, payload.request_id)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Batch retrieval error: {exc}")


class GenerateImagePromptRequest(BaseModel):
    description: str
    style: str = "photorealistic"


class GenerateImagePromptResponse(BaseModel):
    prompt: str
    negative_prompt: str
    quality: dict | None = None


class AnalyzeContentRequest(BaseModel):
    content: str
    platform: str


class AnalyzeContentResponse(BaseModel):
    sentiment: str
    readability_score: float
    estimated_reach: str
    suggestions: list[str]
    hashtag_score: int
    engagement_prediction: str
    plain_english_issues: list[dict] = []
    average_sentence_words: float = 0.0
    seo_score: dict | None = None
    spellcheck_issues: list[dict] | None = None


class SeoRequest(BaseModel):
    content: str
    platform: str = "linkedin"
    title: str | None = None


class SeoResponse(BaseModel):
    platform: str
    score: dict
    keywords: list[dict]
    meta: dict
    open_graph: dict
    character_count: int
    hashtag_count: int
    link_count: int


@router.post("/generate-image-prompt", response_model=GenerateImagePromptResponse)
async def generate_image_prompt(
    request: GenerateImagePromptRequest,
    current_user: User = Depends(get_current_user),
):
    """Enhance a rough description into an optimised FLUX / SD image prompt."""
    prompt = f"""You are an expert at writing image generation prompts for FLUX and Stable Diffusion models.

Convert this rough idea into a highly detailed, optimised image prompt:

Idea: "{request.description}"
Requested style: {request.style}

Rules:
- Write a rich, descriptive positive prompt (lighting, composition, mood, colours, camera details)
- Tailor the keywords to the requested style
- Keep prompts concise but dense with useful descriptors (under 120 words)
- Write a negative_prompt listing things to exclude

Return JSON with exactly:
- prompt: string (the optimised positive prompt)
- negative_prompt: string (what to exclude)"""

    schema = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string"},
            "negative_prompt": {"type": "string"},
        },
        "required": ["prompt", "negative_prompt"],
    }

    result = await call_inference(prompt, provider_name="dmr", schema=schema)
    raw_prompt = result.get("prompt", request.description)
    raw_neg = result.get("negative_prompt", "blurry, low quality, watermark, text overlay, logo, nsfw")

    # ── Quality pipeline: spellcheck + NLP + SEO on the enhanced prompt text.
    from app.services.media_quality import apply_media_quality

    quality = await apply_media_quality(
        prompt=raw_prompt,
        negative_prompt=raw_neg,
        caption=raw_prompt,  # treat the prompt as caption for NLP/SEO scoring
        platform="instagram",
    )

    return GenerateImagePromptResponse(
        prompt=quality.prompt or raw_prompt,
        negative_prompt=quality.negative_prompt or raw_neg,
        quality=quality.to_dict(),
    )


class AutoConfigureRequest(BaseModel):
    prompt: str
    context: str = "auto"  # "image" | "carousel" | "auto"


class AutoConfigureResponse(BaseModel):
    task_type: str  # "image" | "carousel" | "text"
    model: str
    steps: int
    style: str
    platform: str
    tone: str
    num_slides: int
    enhanced_prompt: str | None = None
    negative_prompt: str | None = None
    quality: dict | None = None


@router.post("/auto-configure", response_model=AutoConfigureResponse)
async def auto_configure(
    request: AutoConfigureRequest,
    current_user: User = Depends(get_current_user),
):
    """Analyse a free-text prompt and return the best task type, model, and settings."""
    ctx_hint = {
        "image": " The user is on the image-generation page — default to task_type=image.",
        "carousel": " The user is on the carousel creation page — default to task_type=carousel.",
        "auto": "",
    }.get(request.context, "")

    llm_prompt = (
        f"You are an AI workflow router. Analyse the user's prompt and decide the best task type, "
        f"Cloudflare Workers AI model, and generation settings.{ctx_hint}\n\n"
        f'User prompt: "{request.prompt}"\n\n'
        "Rules:\n"
        '- task_type must be one of: "image", "carousel", "text"\n'
        '- For image tasks use model "@cf/black-forest-labs/flux-1-schnell"\n'
        '- For text/carousel tasks use model "@cf/meta/llama-3.3-70b-instruct-fp8-fast"\n'
        "- steps: 4 (fast, abstract/simple), 6 (balanced, most cases), 8 (best, photorealistic/detailed)\n"
        "- style: one of photorealistic, professional, cinematic, illustration, abstract, dark\n"
        "- platform: one of linkedin, instagram, twitter — infer from context clues "
        "(professional→linkedin, visual/lifestyle→instagram, short→twitter); default to linkedin\n"
        "- tone: one of professional, casual, inspirational, educational, humorous — "
        "infer from prompt; default professional\n"
        "- num_slides: 3-8 for carousel, infer from topic complexity; default 5\n"
        "- enhanced_prompt: if task_type is image, write an optimised FLUX prompt (under 100 words); else null\n"
        "- negative_prompt: if task_type is image, list exclusions; else null\n\n"
        "Return JSON with: task_type, model, steps, style, platform, tone, num_slides, "
        "enhanced_prompt, negative_prompt"
    )

    schema = {
        "type": "object",
        "properties": {
            "task_type": {"type": "string"},
            "model": {"type": "string"},
            "steps": {"type": "integer"},
            "style": {"type": "string"},
            "platform": {"type": "string"},
            "tone": {"type": "string"},
            "num_slides": {"type": "integer"},
            "enhanced_prompt": {"type": "string"},
            "negative_prompt": {"type": "string"},
        },
        "required": ["task_type", "model", "steps", "style", "platform", "tone", "num_slides"],
    }

    def _str_or_join(v: object) -> str | None:
        if v is None:
            return None
        if isinstance(v, list):
            return ", ".join(str(x) for x in v)
        return str(v)

    result = await call_inference(llm_prompt, provider_name="dmr", schema=schema)
    raw_enhanced = _str_or_join(result.get("enhanced_prompt"))
    raw_neg = _str_or_join(result.get("negative_prompt"))

    # ── Quality pipeline: spellcheck + NLP + SEO on the enhanced prompt text.
    quality_report = None
    enhanced_prompt = raw_enhanced
    negative_prompt = raw_neg
    if raw_enhanced:
        from app.services.media_quality import apply_media_quality

        quality = await apply_media_quality(
            prompt=raw_enhanced,
            negative_prompt=raw_neg or "",
            caption=raw_enhanced,  # treat the prompt as caption for NLP/SEO scoring
            platform=str(result.get("platform", "linkedin")),
        )
        enhanced_prompt = quality.prompt or raw_enhanced
        negative_prompt = quality.negative_prompt or raw_neg
        quality_report = quality.to_dict()

    return AutoConfigureResponse(
        task_type=str(result.get("task_type") or "image"),
        model=str(result.get("model") or CF_TXT2IMG_FREE),
        steps=int(result.get("steps") or 6),
        style=str(result.get("style") or "photorealistic"),
        platform=str(result.get("platform") or "linkedin"),
        tone=str(result.get("tone") or "professional"),
        num_slides=int(result.get("num_slides") or 5),
        enhanced_prompt=enhanced_prompt,
        negative_prompt=negative_prompt,
        quality=quality_report,
    )


@router.post("/analyze-content", response_model=AnalyzeContentResponse)
async def analyze_content(request: AnalyzeContentRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    hashtag_count = request.content.count("#")
    char_count = len(request.content)

    platform_limits = {
        "twitter": 280,
        "linkedin": 3000,
        "instagram": 2200,
        "facebook": 63206,
        "threads": 500,
        "tiktok": 2200,
    }
    limit = platform_limits.get(request.platform, 3000)

    prompt = f"""Analyze this {request.platform} post and return a quality assessment:

Post: "{request.content}"
Character count: {char_count} / {limit}
Hashtag count: {hashtag_count}

Return JSON with:
- sentiment: (positive, neutral, negative)
- readability_score: float 0-10
- estimated_reach: (low, medium, high, viral)
- suggestions: array of 2-4 actionable improvement tips
- hashtag_score: int 0-10 (0=none, 10=optimal count for platform)
- engagement_prediction: (low, medium, high)"""

    schema = {
        "type": "object",
        "properties": {
            "sentiment": {"type": "string"},
            "readability_score": {"type": "number"},
            "estimated_reach": {"type": "string"},
            "suggestions": {"type": "array", "items": {"type": "string"}},
            "hashtag_score": {"type": "integer"},
            "engagement_prediction": {"type": "string"},
        },
        "required": ["sentiment", "readability_score", "estimated_reach", "suggestions", "hashtag_score", "engagement_prediction"],
    }

    try:
        result = await call_inference(prompt, provider_name="dmr", schema=schema, platform=request.platform)
    except Exception:
        result = {
            "sentiment": "neutral",
            "readability_score": 7.0,
            "estimated_reach": "medium",
            "suggestions": [],
            "hashtag_score": 5,
            "engagement_prediction": "medium",
        }

    plain_english_issues = [
        {
            "field": issue.field,
            "reason": issue.reason,
            "matches": issue.matches,
        }
        for issue in check_plain_english(request.content)
    ]

    sentences = [s for s in re.split(r"[.!?]+", request.content) if s.strip()]
    avg_sentence_words = sum(len(s.split()) for s in sentences) / max(1, len(sentences)) if sentences else 0.0

    # ── SEO scoring + spellcheck issues ────────────────────────────────
    from app.services import seo as _seo_service

    seo_score = None
    try:
        team = await db.get(Team, team_id)
        seo_result = await _seo_service.analyze_seo(
            text=request.content,
            platform=request.platform,
            db=db,
            team_id=team.id if team else None,
        )
        seo_score = seo_result.get("score", {})
    except Exception:
        pass

    spellcheck_issues = None
    try:
        import httpx as _httpx

        from app.core.config import get_settings as _get_settings

        _settings = _get_settings()
        async with _httpx.AsyncClient(timeout=8.0) as _client:
            _resp = await _client.post(
                f"{_settings.LANGUAGETOOL_URL.rstrip('/')}/v2/check",
                data={"text": request.content, "language": "en-US"},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            _resp.raise_for_status()
            spellcheck_issues = _resp.json().get("matches", [])
    except Exception:
        pass

    return AnalyzeContentResponse(
        sentiment=result.get("sentiment", "neutral"),
        readability_score=float(result.get("readability_score", 7.0)),
        estimated_reach=result.get("estimated_reach", "medium"),
        suggestions=result.get("suggestions", []) + [i["reason"] for i in plain_english_issues],
        hashtag_score=int(result.get("hashtag_score", 5)),
        engagement_prediction=result.get("engagement_prediction", "medium"),
        plain_english_issues=plain_english_issues,
        average_sentence_words=round(avg_sentence_words, 1),
        seo_score=seo_score,
        spellcheck_issues=spellcheck_issues,
    )


@router.post("/seo", response_model=SeoResponse)
async def analyze_seo_endpoint(request: SeoRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Analyze content for SEO: keywords, score, meta title/description, and recommendations."""
    team = await db.get(Team, team_id)
    team_id = team.id if team else None

    result = await seo.analyze_seo(
        request.content,
        platform=request.platform,
        title=request.title,
        db=db,
        team_id=team_id,
    )
    return SeoResponse(**result)


class NlpCheckRequest(BaseModel):
    content: str
    platform: str = "linkedin"


class NlpCheckResponse(BaseModel):
    score: int
    avg_sentence_words: float
    issue_count: int
    issues: list[dict] = []
    recommendations: list[str] = []


_NLP_REASON_LABELS = {
    "jargon_or_buzzwords": "Jargon / buzzwords",
    "long_sentences": "Sentences too long",
    "long_uncommon_words": "Uncommon long words",
    "weak_hook": "Weak hook",
    "generic_hook": "Generic hook opener",
    "ai_tell_phrases": "AI-tell phrases",
    "em_dash": "Em dash",
    "flat_rhythm": "Flat sentence rhythm",
    "no_specifics": "No specifics",
    "missing_cta": "No CTA / question",
    "missing_ps": "Missing P.S.",
}


@router.post("/nlp-check", response_model=NlpCheckResponse)
async def nlp_check_endpoint(
    request: NlpCheckRequest,
    current_user: User = Depends(get_current_user),
):
    """Deterministic NLP score — Sofia Kakkava rules + plain-English, no AI call.

    Safe to invoke live (debounced) while the user types. Scores the copy
    against the Marketing-on-Autopilot playbook: hook, AI tells, em dashes,
    rhythm, specifics, CTA, P.S. — plus the jargon/long-sentence checks.
    """
    from app.services.plain_english import sofia_nlp_score

    score, issues = sofia_nlp_score(request.content)
    sentences = [s.strip() for s in re.split(r"[.!?]+", request.content) if s.strip()]
    avg = round(sum(len(s.split()) for s in sentences) / len(sentences), 1) if sentences else 0.0
    recommendations = [f"{_NLP_REASON_LABELS.get(i.reason, i.reason)}: {i.matches[0] if i.matches else i.snippet[:80]}" for i in issues]
    return NlpCheckResponse(
        score=score,
        avg_sentence_words=avg,
        issue_count=len(issues),
        issues=[asdict(i) for i in issues],
        recommendations=recommendations,
    )


class ContentScoreRequest(BaseModel):
    content: str
    platform: str
    hashtags: list[str] = []


class ContentScoreResponse(BaseModel):
    readability: float
    engagement: float
    hashtag_quality: float
    length_fit: float
    overall: float
    hashtag_strategy: dict | None = None


@router.post("/score-content", response_model=ContentScoreResponse)
async def score_content_endpoint(
    request: ContentScoreRequest,
    current_user: User = Depends(get_current_user),
):
    """Score content on readability, engagement, hashtag quality, and length fit.

    Uses a heuristic four-dimension scoring system (no AI call required).
    Optionally builds a three-tier hashtag strategy (Safe/Rising/Niche).
    """
    from app.services.content_scorer import build_hashtag_strategy, score_content

    score = score_content(request.content, request.platform, request.hashtags)
    strategy = build_hashtag_strategy(
        topic=request.content.split("\n")[0][:80] if request.content else "social",
        platform=request.platform,
        existing_tags=request.hashtags,
    )
    return ContentScoreResponse(
        **score.to_dict(),
        hashtag_strategy=strategy.to_dict(),
    )


class GenerateImageRequest(BaseModel):
    prompt: str
    negative_prompt: str = ""
    cfg_scale: float = 3.5
    seed: int = 0
    steps: int = 4
    width: int = 1024
    height: int = 1024
    provider: str = "local-diffusers"  # local-diffusers | cloudflare | nvidia-flux-dev
    model: str | None = None  # e.g. "@cf/black-forest-labs/flux-1-schnell"


class GenerateImageResponse(BaseModel):
    image_base64: str
    format: str = "base64"
    prompt: str
    similar_content: list[str] = []
    asset_id: uuid.UUID | None = None
    storage_path: str | None = None
    public_url: str | None = None  # R2/MinIO URL — required by Telegram sendPhoto
    quality: dict | None = None


@router.post("/generate-image", response_model=GenerateImageResponse)
async def generate_image(request: GenerateImageRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Generate an image via a text-to-image provider (local Diffusers, Cloudflare, or NVIDIA FLUX)."""
    import base64

    from app.services.inference import (
        _call_local_diffusers_txt2img,
        _call_workers_ai_image,
        _get_provider_config,
        _is_workers_ai_image_model,
    )

    team = await db.get(Team, team_id)
    team_id = team.id if team else None
    if team_id:
        await check_quota("ai_calls_per_month", team_id, db)

    # Enhance prompt with brand visual identity if available
    enhanced_prompt = request.prompt
    try:
        from app.models.brand import Brand, BrandVisual, BrandVoice
        from app.services.brand_assets import build_brand_image_prompt

        brand_result = await db.execute(select(Brand).where(Brand.team_id == team_id))
        brand = brand_result.scalars().first()
        if brand:
            visual_result = await db.execute(select(BrandVisual).where(BrandVisual.brand_id == brand.id))
            visual = visual_result.scalars().first()
            voice_result = await db.execute(select(BrandVoice).where(BrandVoice.brand_id == brand.id))
            voice = voice_result.scalars().first()
            if visual:
                visual_dict = {
                    "primary_color": visual.primary_color,
                    "accent_color": visual.accent_color,
                    "neutral_colors": visual.neutral_colors,
                    "image_style": visual.image_style,
                    "photography_direction": visual.photography_direction,
                }
                voice_dict = None
                if voice:
                    voice_dict = {"tone_dimensions": voice.tone_dimensions}
                enhanced_prompt = build_brand_image_prompt(visual_dict, voice_dict, request.prompt)
    except Exception:
        pass  # Brand enhancement is optional

    # Check chroma for similar generated images before submitting
    similar: list[str] = []
    if team:
        similar = await chroma_client.query_similar(str(team.id), enhanced_prompt, n_results=3)

    # ── Infographic detection: if the prompt asks for an infographic, poster,
    # or text-heavy visual, generate a text-free background and overlay
    # correctly-spelled text via PIL. AI image models cannot spell.
    from app.services.infographic_renderer import (
        generate_infographic_content,
        is_infographic_request,
        render_infographic,
        sanitize_prompt_for_background,
    )

    is_infographic = is_infographic_request(request.prompt)
    infographic_content = None
    gen_prompt = enhanced_prompt
    gen_negative = request.negative_prompt
    if is_infographic:
        logger.info("[ai/generate-image] Infographic detected — generating text-free background + PIL text overlay")
        try:
            infographic_content = await generate_infographic_content(request.prompt)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ai/generate-image] Infographic content generation failed: {exc}")
            is_infographic = False

        if is_infographic:
            gen_prompt = sanitize_prompt_for_background(enhanced_prompt)
            gen_negative = (
                f"{request.negative_prompt}, text, words, letters, writing, typography, labels, numbers, signs, characters, fonts, glyphs"
                if request.negative_prompt
                else "text, words, letters, writing, typography, labels, numbers, signs, characters, fonts, glyphs"
            )

    provider_name = request.provider or "local-diffusers"

    if provider_name == "local-diffusers":
        # Local Diffusers text-to-image (SD 1.5, GPU — free, no API key).
        # Falls back to Cloudflare on failure.
        result = None
        try:
            result = await _call_local_diffusers_txt2img(
                prompt=gen_prompt,
                negative_prompt=gen_negative,
                width=request.width,
                height=request.height,
                steps=request.steps,
                cfg_scale=request.cfg_scale,
                seed=request.seed,
            )
        except HTTPException as exc:
            logger.warning(f"[ai/generate-image] Local Diffusers failed ({exc.status_code}: {exc.detail[:80]}), falling back to Cloudflare")

        if result is None:
            # Fall back to Cloudflare Workers AI (the ONLY cloud fallback)
            from app.services.cf_models import CF_TXT2IMG_FREE

            _, model, api_key = await _get_provider_config("cloudflare", team_id, db)
            # Use request.model if provided; otherwise use CF_TXT2IMG_FREE (not the
            # team's text model, which may be a chat model like llama-3.2-3b).
            model = request.model or CF_TXT2IMG_FREE
            if not _is_workers_ai_image_model(model):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"'{model}' is not a Workers AI text-to-image model. Use a model like "
                        f"'@cf/black-forest-labs/flux-2-klein-9b' or '@cf/black-forest-labs/flux-1-schnell'."
                    ),
                )
            try:
                result = await _call_workers_ai_image(
                    prompt=gen_prompt,
                    model=model,
                    api_key=api_key,
                    negative_prompt=gen_negative,
                    width=request.width,
                    height=request.height,
                    steps=request.steps,
                    cfg_scale=request.cfg_scale,
                )
            except HTTPException as exc:
                logger.warning(f"[ai/generate-image] CF also failed ({exc.status_code})")

            if result is None:
                raise HTTPException(
                    status_code=502,
                    detail="All image generation providers exhausted (local Diffusers + Cloudflare failed)",
                )

        image_base64 = result["image_base64"]
    elif provider_name == "cloudflare":
        # Cloudflare Workers AI text-to-image (SDXL / FLUX models).
        from app.services.cf_models import CF_TXT2IMG_FREE

        _, model, api_key = await _get_provider_config("cloudflare", team_id, db)
        model = request.model or model or CF_TXT2IMG_FREE
        if not _is_workers_ai_image_model(model):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"'{model}' is not a Workers AI text-to-image model. Use a model like "
                    f"'@cf/black-forest-labs/flux-2-klein-9b' or '@cf/black-forest-labs/flux-1-schnell'."
                ),
            )
        result = None
        try:
            result = await _call_workers_ai_image(
                prompt=gen_prompt,
                model=model,
                api_key=api_key,
                negative_prompt=gen_negative,
                width=request.width,
                height=request.height,
                steps=request.steps,
                cfg_scale=request.cfg_scale,
            )
        except HTTPException as exc:
            logger.warning(f"[ai/generate-image] CF failed ({exc.status_code})")

        if result is None:
            raise HTTPException(
                status_code=502,
                detail="Cloudflare image generation failed (no fallback configured — local Diffusers is the primary, CF is the only cloud fallback)",
            )

        image_base64 = result["image_base64"]
    else:
        # NVIDIA FLUX.1-dev (cloud) — default provider.
        base_url, model, api_key = await _get_provider_config(provider_name, team_id, db)
        if not api_key:
            raise HTTPException(
                status_code=400, detail=f"No API key configured for {provider_name}. Add NVIDIA_API_KEY in .env or configure in Settings → AI Providers."
            )
        image_bytes = await _call_nvidia_flux_dev(
            prompt=request.prompt,
            base_url=base_url,
            api_key=api_key,
            negative_prompt=request.negative_prompt,
            cfg_scale=request.cfg_scale,
            seed=request.seed,
            steps=request.steps,
        )
        image_base64 = base64.b64encode(image_bytes).decode("utf-8")

    # ── Infographic text overlay: composite correctly-spelled text via PIL.
    if is_infographic and infographic_content:
        try:
            final_bytes = render_infographic(
                infographic_content,
                base64.b64decode(image_base64),
                width=request.width or 1024,
                height=request.height or 1024,
            )
            image_base64 = base64.b64encode(final_bytes).decode()
            logger.info("[ai/generate-image] Infographic text overlay applied successfully")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ai/generate-image] Infographic overlay failed, using raw background: {exc}")

    # Store prompt in chroma so future generations can detect duplicates
    if team and request.prompt:
        await chroma_client.add_content(str(team.id), str(uuid.uuid4()), request.prompt)

    # Persist to disk + media_assets table so it appears in the Media Library
    asset = None
    if team:
        asset = await persist_generated_image(
            db,
            team_id=team.id,
            user_id=current_user.id,
            image_bytes=base64.b64decode(image_base64),
            prompt=request.prompt,
            source="ai-generated",
        )

    # Auto-save successful generation as a reusable workflow template
    if asset and team:
        try:
            await _save_generation_template(
                db=db,
                team=team,
                user=current_user,
                name=f"Image: {request.prompt[:60]}",
                category="image",
                prompt_template=request.prompt,
                settings={
                    "type": "image",
                    "provider": provider_name,
                    "model": request.model or CF_TXT2IMG_FREE,
                    "steps": request.steps,
                    "negative_prompt": request.negative_prompt,
                    "cfg_scale": request.cfg_scale,
                    "seed": request.seed,
                },
                tags=["image", "auto-saved"],
            )
        except Exception:
            pass

    # ── Media quality pipeline: spellcheck + NLP + SEO on associated text.
    # Image bytes are never touched; only prompt/caption/alt_text/tags.
    quality_report = None
    if asset:
        from app.services.media_quality import apply_media_quality, persist_media_quality_metadata

        quality = await apply_media_quality(
            prompt=asset.generation_prompt or request.prompt,
            caption=asset.ai_caption or "",
            alt_text=asset.alt_text or "",
            tags=asset.tags or [],
            platform="instagram",
            db=db,
            team_id=team_id,
        )
        await persist_media_quality_metadata(asset, quality, db)
        quality_report = quality.to_dict()

    return GenerateImageResponse(
        image_base64=image_base64,
        format="base64",
        prompt=request.prompt,
        similar_content=similar,
        asset_id=asset.id if asset else None,
        storage_path=asset.storage_path if asset else None,
        public_url=asset.public_url if asset else None,
        quality=quality_report,
    )


class GenerateImagePipelineRequest(BaseModel):
    """Request for FLUX pipeline: text-to-image -> image-to-image enhancement."""

    prompt: str
    negative_prompt: str = ""
    enhance_prompt: str = "Enhance image quality, improve details, fix artifacts, professional photography"
    cfg_scale: float = 5.0
    seed: int = 0
    steps: int = 30
    width: int = 1024
    height: int = 1024
    enhance_cfg_scale: float = 3.5
    enhance_steps: int = 20


class GenerateImagePipelineResponse(BaseModel):
    """Response for FLUX pipeline generation."""

    image_base64: str
    format: str = "base64"
    prompt: str
    similar_content: list[str] = []
    draft_id: str | None = None
    asset_id: uuid.UUID | None = None
    storage_path: str | None = None
    quality: dict | None = None


@router.post("/generate-image-pipeline", response_model=GenerateImagePipelineResponse)
async def generate_image_pipeline(
    request: GenerateImagePipelineRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """Full pipeline: FLUX.1-dev (text-to-image) -> FLUX.1-Kontext-dev (image-to-image enhancement)."""
    import base64

    team = await db.get(Team, team_id)
    team_id = team.id if team else None
    if team_id:
        await check_quota("ai_calls_per_month", team_id, db)

    # Check chroma for similar generated images before submitting
    similar: list[str] = []
    if team:
        similar = await chroma_client.query_similar(str(team.id), request.prompt, n_results=3)

    # Get provider configs for both models
    from app.services.inference import _get_provider_config

    flux_dev_url, _, flux_dev_key = await _get_provider_config("nvidia-flux-dev", team_id, db)
    flux_kontext_url, _, flux_kontext_key = await _get_provider_config("nvidia-flux", team_id, db)

    if not flux_dev_key:
        raise HTTPException(
            status_code=400, detail="No API key configured for NVIDIA FLUX.1-dev. Add it in Settings → AI Providers (provider name: 'nvidia-flux-dev')."
        )
    if not flux_kontext_key:
        raise HTTPException(
            status_code=400, detail="No API key configured for NVIDIA FLUX.1-Kontext-dev. Add it in Settings → AI Providers (provider name: 'nvidia-flux')."
        )

    # Call full pipeline
    image_bytes = await _call_nvidia_flux_pipeline(
        prompt=request.prompt,
        flux_dev_url=flux_dev_url,
        flux_dev_key=flux_dev_key,
        flux_kontext_url=flux_kontext_url,
        flux_kontext_key=flux_kontext_key,
        negative_prompt=request.negative_prompt,
        enhance_prompt=request.enhance_prompt,
        cfg_scale=request.cfg_scale,
        seed=request.seed,
        steps=request.steps,
        width=request.width,
        height=request.height,
        enhance_cfg_scale=request.enhance_cfg_scale,
        enhance_steps=request.enhance_steps,
    )

    # Convert to base64 for response
    image_base64 = base64.b64encode(image_bytes).decode("utf-8")

    # Save as draft
    draft_id = None
    if team:
        draft_id = str(uuid.uuid4())
        await chroma_client.add_content(
            str(team.id),
            draft_id,
            f"DRAFT:{request.prompt}|||{image_base64[:100]}...",
        )

    # Persist to disk + media_assets table so it appears in the Media Library
    asset = None
    if team:
        asset = await persist_generated_image(
            db,
            team_id=team.id,
            user_id=current_user.id,
            image_bytes=image_bytes,
            prompt=request.prompt,
            source="ai-generated",
        )

    # ── Media quality pipeline: spellcheck + NLP + SEO on associated text.
    quality_report = None
    if asset:
        from app.services.media_quality import apply_media_quality, persist_media_quality_metadata

        quality = await apply_media_quality(
            prompt=asset.generation_prompt or request.prompt,
            caption=asset.ai_caption or "",
            alt_text=asset.alt_text or "",
            tags=asset.tags or [],
            platform="instagram",
            db=db,
            team_id=team_id,
        )
        await persist_media_quality_metadata(asset, quality, db)
        quality_report = quality.to_dict()

    return GenerateImagePipelineResponse(
        image_base64=image_base64,
        format="base64",
        prompt=request.prompt,
        similar_content=similar,
        draft_id=draft_id,
        asset_id=asset.id if asset else None,
        storage_path=asset.storage_path if asset else None,
        quality=quality_report,
    )


class SaveDraftRequest(BaseModel):
    """Save generated image as draft."""

    prompt: str
    image_base64: str
    enhanced_prompt: str | None = None
    platform: str | None = None
    caption: str | None = None
    hashtags: list[str] = []


class SaveDraftResponse(BaseModel):
    draft_id: str
    message: str


@router.post("/save-draft", response_model=SaveDraftResponse)
async def save_draft(request: SaveDraftRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Save generated image as draft for later posting."""
    team = await db.get(Team, team_id)

    if not team:
        raise HTTPException(status_code=404, detail="Team not found")

    draft_id = str(uuid.uuid4())

    # Store full draft data in chroma
    draft_data = {
        "prompt": request.prompt,
        "image_base64": request.image_base64,
        "enhanced_prompt": request.enhanced_prompt,
        "platform": request.platform,
        "caption": request.caption,
        "hashtags": request.hashtags,
        "created_at": str(datetime.utcnow()),
    }

    await chroma_client.add_content(
        str(team.id),
        draft_id,
        f"DRAFT:{json.dumps(draft_data)}",
    )

    return SaveDraftResponse(draft_id=draft_id, message="Draft saved successfully")


class DraftItem(BaseModel):
    draft_id: str
    prompt: str
    image_base64: str
    enhanced_prompt: str | None = None
    platform: str | None = None
    caption: str | None = None
    hashtags: list[str] = []
    created_at: str


class ListDraftsResponse(BaseModel):
    drafts: list[DraftItem]


@router.get("/drafts", response_model=ListDraftsResponse)
async def list_drafts(team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """List all saved drafts for the current user's team."""
    team = await db.get(Team, team_id)

    if not team:
        raise HTTPException(status_code=404, detail="Team not found")

    # Query chroma for drafts
    results = await chroma_client.query_similar(str(team.id), "DRAFT:", n_results=50)

    drafts = []
    for result in results:
        if result.startswith("DRAFT:"):
            import json

            try:
                draft_data = json.loads(result[6:])  # Remove "DRAFT:" prefix
                drafts.append(
                    DraftItem(
                        draft_id="",  # We don't have the ID easily from chroma query
                        prompt=draft_data.get("prompt", ""),
                        image_base64=draft_data.get("image_base64", ""),
                        enhanced_prompt=draft_data.get("enhanced_prompt"),
                        platform=draft_data.get("platform"),
                        caption=draft_data.get("caption"),
                        hashtags=draft_data.get("hashtags", []),
                        created_at=draft_data.get("created_at", ""),
                    )
                )
            except Exception:
                pass

    return ListDraftsResponse(drafts=drafts)


class PostDraftRequest(BaseModel):
    draft_id: str
    platform: str  # linkedin, twitter, instagram, facebook, threads, tiktok
    account_id: str | None = None
    caption: str | None = None
    hashtags: list[str] = []


class PostDraftResponse(BaseModel):
    success: bool
    post_id: str | None = None
    message: str


@router.post("/post-draft", response_model=PostDraftResponse)
async def post_draft(request: PostDraftRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Post a saved draft to the selected social platform."""
    from app.models.social_account import SocialAccount

    team = await db.get(Team, team_id)
    if not team:
        raise HTTPException(status_code=404, detail="Team not found")

    # Resolve social account
    if request.account_id:
        account = (
            await db.execute(
                select(SocialAccount).where(
                    SocialAccount.id == request.account_id,
                    SocialAccount.team_id == team.id,
                )
            )
        ).scalar_one_or_none()
    else:
        accounts = (
            (
                await db.execute(
                    select(SocialAccount).where(
                        SocialAccount.team_id == team.id,
                        SocialAccount.platform == request.platform,
                        SocialAccount.status == "active",
                    )
                )
            )
            .scalars()
            .all()
        )
        # Instagram has two live lanes: prefer business_login
        # (graph.instagram.com) — fb_onboarding dies on Graph #10 when the
        # Page↔IG business link breaks.
        account = next(
            (a for a in accounts if (getattr(a, "meta_data", None) or {}).get("login_type") == "business_login"),
            accounts[0] if accounts else None,
        )
    if not account:
        raise HTTPException(status_code=404, detail=f"No connected {request.platform} account found")

    # Fetch draft from Chroma
    raw = await chroma_client.get_content(str(team.id), request.draft_id)
    if not raw or not raw.startswith("DRAFT:"):
        raise HTTPException(status_code=404, detail="Draft not found")

    try:
        draft_data = json.loads(raw[6:])
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=422, detail=f"Draft is corrupted: {exc}")

    # Persist draft image as a media asset (if present)
    media_ids: list[uuid.UUID] = []
    image_base64 = draft_data.get("image_base64") or ""
    if image_base64:
        try:
            image_bytes = base64.b64decode(image_base64)
            asset = await persist_generated_image(
                db,
                team_id=team.id,
                user_id=current_user.id,
                image_bytes=image_bytes,
                prompt=draft_data.get("prompt", "post-draft"),
                source="post-draft",
            )
            media_ids.append(asset.id)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Could not process draft image: {exc}")

    caption = request.caption or draft_data.get("caption") or ""
    hashtags = request.hashtags or draft_data.get("hashtags") or []

    post = Post(
        team_id=team.id,
        user_id=current_user.id,
        status=PostStatus.SCHEDULED,
        content_text=caption,
        media_ids=media_ids,
        hashtags=hashtags,
        link_url=draft_data.get("link_url"),
        platform_specific={request.platform: {"caption": caption, "hashtags": hashtags}},
        scheduled_at=datetime.now(UTC),
    )
    db.add(post)
    await db.flush()
    db.add(PostTarget(post_id=post.id, social_account_id=account.id, status="pending"))
    await db.commit()
    await db.refresh(post)

    # Queue for immediate publishing
    try:
        with celery_app.connection_or_acquire() as conn:
            publish_post_now.apply_async(
                args=[str(post.id), [str(account.id)]],
                connection=conn,
            )
            process_publish_queue.apply_async(connection=conn, countdown=2)
    except Exception as exc:
        return PostDraftResponse(
            success=False,
            post_id=str(post.id),
            message=f"Draft saved but could not be queued: {type(exc).__name__}: {exc}",
        )

    return PostDraftResponse(
        success=True,
        post_id=str(post.id),
        message=f"Draft queued for {request.platform}",
    )


def _validate_comfyui_job_id(job_id: str) -> str:
    """Return a validated ComfyUI job ID.

    The regex matches only safe characters; the original value is returned so
    CodeQL's taint tracker sees the validated input as a sanitizer.
    """
    if not re.fullmatch(r"^[a-zA-Z0-9\-]{1,64}$", job_id):
        raise HTTPException(status_code=400, detail="Invalid job ID")
    return job_id


@router.get("/generate-image/{job_id}")
async def get_image_status(job_id: str, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    safe_job_id = _validate_comfyui_job_id(job_id)

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{settings.COMFYUI_URL}/history/{safe_job_id}")
            if resp.status_code == 200:
                history = resp.json()
                if safe_job_id in history:
                    outputs = history[safe_job_id].get("outputs", {})
                    for node_output in outputs.values():
                        images = node_output.get("images", [])
                        if images:
                            filename = images[0]["filename"]
                            subfolder = images[0].get("subfolder", "")
                            folder_type = images[0].get("type", "output")

                            # Persist the generated image into media_assets so it
                            # shows up in the Media Library (once per job).
                            asset_id = None
                            storage_path = None
                            team = await db.get(Team, team_id)
                            if team:
                                existing = await db.execute(select(MediaAsset).where(MediaAsset.generation_prompt == f"comfyui:{safe_job_id}"))
                                if existing.scalars().first() is None:
                                    img_resp = await client.get(
                                        f"{settings.COMFYUI_URL}/view",
                                        params={
                                            "filename": filename,
                                            "subfolder": subfolder,
                                            "type": folder_type,
                                        },
                                    )
                                    if img_resp.status_code == 200:
                                        ext = os.path.splitext(filename)[1] or ".png"
                                        asset = await persist_generated_image(
                                            db,
                                            team_id=team.id,
                                            user_id=current_user.id,
                                            image_bytes=img_resp.content,
                                            prompt=f"comfyui:{job_id}",
                                            source="comfyui",
                                            extension=ext,
                                        )
                                        # Keep the human-readable ComfyUI filename and a stable
                                        # internal key for duplicate detection.
                                        asset.filename = filename
                                        asset.generation_prompt = f"comfyui:{safe_job_id}"
                                        asset.alt_text = f"comfyui:{safe_job_id}"
                                        await db.commit()
                                        await db.refresh(asset)
                                        asset_id = asset.id
                                        storage_path = asset.storage_path

                            return {
                                "job_id": job_id,
                                "status": "completed",
                                "image_url": f"{settings.COMFYUI_URL}/view?filename={filename}",
                                "asset_id": str(asset_id) if asset_id else None,
                                "storage_path": storage_path,
                            }
                return {"job_id": job_id, "status": "processing"}
    except Exception:
        pass
    return {"job_id": job_id, "status": "unknown"}


class GenerateImageFluxRequest(BaseModel):
    """Request for NVIDIA FLUX.1-Kontext-dev text-to-image generation."""

    prompt: str
    negative_prompt: str = ""
    cfg_scale: float = 3.5
    seed: int = 0
    steps: int = 20


class GenerateImageFluxResponse(BaseModel):
    """Response for NVIDIA FLUX text-to-image generation."""

    image_base64: str
    format: str = "base64"
    prompt: str
    asset_id: uuid.UUID | None = None
    storage_path: str | None = None
    quality: dict | None = None


@router.post("/generate-image-flux")
async def generate_image_flux(
    request: GenerateImageFluxRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """Generate image using NVIDIA's hosted FLUX.1-Kontext-dev API."""
    import base64

    team = await db.get(Team, team_id)
    team_id = team.id if team else None
    if team_id:
        await check_quota("ai_calls_per_month", team_id, db)

    # Get provider config
    from app.services.inference import _get_provider_config

    base_url, model, api_key = await _get_provider_config("nvidia-flux", team_id, db)

    if not api_key:
        raise HTTPException(status_code=400, detail="No API key configured for NVIDIA FLUX. Add it in Settings → AI Providers (provider name: 'nvidia-flux').")

    # Call NVIDIA FLUX API - returns binary image data
    image_bytes = await _call_nvidia_flux(
        prompt=request.prompt,
        base_url=base_url,
        api_key=api_key,
        cfg_scale=request.cfg_scale,
        seed=request.seed,
        steps=request.steps,
    )

    # Convert to base64 for response
    image_base64 = base64.b64encode(image_bytes).decode("utf-8")

    # Store prompt in chroma for deduplication
    if team and request.prompt:
        await chroma_client.add_content(str(team.id), str(uuid.uuid4()), request.prompt)

    # Persist to disk + media_assets table so it appears in the Media Library
    asset = None
    if team:
        asset = await persist_generated_image(
            db,
            team_id=team.id,
            user_id=current_user.id,
            image_bytes=image_bytes,
            prompt=request.prompt,
            source="ai-generated",
        )

    # ── Media quality pipeline: spellcheck + NLP + SEO on associated text.
    quality_report = None
    if asset:
        from app.services.media_quality import apply_media_quality, persist_media_quality_metadata

        quality = await apply_media_quality(
            prompt=asset.generation_prompt or request.prompt,
            caption=asset.ai_caption or "",
            alt_text=asset.alt_text or "",
            tags=asset.tags or [],
            platform="instagram",
            db=db,
            team_id=team_id,
        )
        await persist_media_quality_metadata(asset, quality, db)
        quality_report = quality.to_dict()

    return GenerateImageFluxResponse(
        image_base64=image_base64,
        format="base64",
        prompt=request.prompt,
        asset_id=asset.id if asset else None,
        storage_path=asset.storage_path if asset else None,
        quality=quality_report,
    )


_PENDING_INDEX_TASKS: set[asyncio.Task] = set()
_MAX_PENDING_INDEX_TASKS = 2


def _schedule_chroma_index(coro) -> None:
    """Run a chroma index write in the background, capped so pending writes
    can't pile up on the shared DMR embedding slot ahead of the next
    request's awaited query_similar. Indexing is best-effort: when the cap
    is reached the write is dropped rather than queued."""
    pending = {t for t in _PENDING_INDEX_TASKS if not t.done()}
    _PENDING_INDEX_TASKS.clear()
    _PENDING_INDEX_TASKS.update(pending)
    if len(_PENDING_INDEX_TASKS) >= _MAX_PENDING_INDEX_TASKS:
        coro.close()
        return
    task = asyncio.create_task(coro)
    _PENDING_INDEX_TASKS.add(task)
    task.add_done_callback(_PENDING_INDEX_TASKS.discard)


@router.post("/generate-content", response_model=GenerateContentResponse)
async def generate_content(
    request: GenerateContentRequest,
    team_id: TeamId,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    original_prompt = request.prompt  # chroma may append similar content below
    # Check chroma for similar existing content before generating
    team_result = await db.execute(select(Team).where(Team.id == team_id))
    team = team_result.scalars().first()
    if team:
        await check_quota("ai_calls_per_month", team.id, db)
        similar = await chroma_client.query_similar(str(team.id), request.prompt, n_results=3)
        if similar:
            # Surface similar content in prompt so Ollama can differentiate
            request = request.model_copy(update={"prompt": f"{request.prompt}\n\n[Note: avoid repeating these similar posts: {similar[:2]}]"})

    # Load brand context for on-brand generation
    brand_dict: dict | None = None
    voice_dict: dict | None = None
    brand_context_str = ""
    if team:
        from app.services.brand_compliance import load_brand_context

        brand_dict, voice_dict, brand_context_str = await load_brand_context(db, team.id)

    # Load saved content prompt template if provided
    saved_template = None
    if request.template_id and team:
        from app.models.workflow import ContentPromptTemplate

        tpl_result = await db.execute(
            select(ContentPromptTemplate).where(
                ContentPromptTemplate.id == request.template_id,
                ContentPromptTemplate.team_id == team.id,
            )
        )
        saved_template = tpl_result.scalar_one_or_none()

    from app.services.content_guides import PLATFORM_GUIDES

    platform_guides = PLATFORM_GUIDES

    guide = platform_guides.get(request.platform, platform_guides["linkedin"])

    # Content pillar (Visibility Era 3P) — explicit pillar, or "auto" picks
    # the pillar least posted in the last 14 days so coverage stays balanced.
    pillar_section = ""
    pillar_obj = None
    if request.pillar and team:
        from app.services.pillars import resolve_pillar

        pillar_obj = await resolve_pillar(db, team.id, request.pillar)
        if pillar_obj:
            pillar_section = (
                f"\n\nCONTENT PILLAR (3P system): {pillar_obj.name}\n"
                f"{pillar_obj.description or ''}\n"
                "This post MUST come from this pillar — match its meaning, "
                "focus and goal. Use the pillar's opening style.\n"
            )

    from app.services.plain_english import (
        PLAIN_ENGLISH_RULES,
        SOFIA_POST_SPEC,
        rewrite_plain_english,
    )

    # Optional web grounding — live SearXNG results so the model can write
    # about current events instead of relying on its knowledge cutoff.
    web_section = ""
    web_sources: list[dict] = []
    if request.web_search:
        from app.services.web_search import format_search_context, web_search

        web_sources = await web_search(request.prompt)
        web_section = f"\n\n{format_search_context(web_sources, request.prompt)}\n" if web_sources else ""

    # Doctrine grounding — recall the most relevant Kakkava Visibility Era
    # corpus chunks for this brief so the piece draws on the source material,
    # not just the baked-in voice signature. Fail-silent when unsynced.
    doctrine_section = ""
    if team:
        from app.services.kakkava import doctrine_context

        doctrine_section = await doctrine_context(team.id, request.prompt, n_results=3)

    # Build prompt — use saved template if available, otherwise default
    brand_section = f"\n\nBRAND CONTEXT:\n{brand_context_str}\n" if brand_context_str else ""
    # Small local models summarize a signature blob instead of applying it —
    # when the voice carries the VEC blueprint, name the required structure.
    signature_keys = set((voice_dict or {}).get("voice_signature") or {})
    structure_hint = (
        "\nStructure (mandatory — Visibility Era blueprint): first line is a "
        "hook naming a situation the reader recognizes, then 2-3 lines of "
        "context, then ONE insight fully explained, then one specific CTA "
        "question. The post must LEAD, not just inform — the reader ends "
        "somewhere different from where they started (where they are → one "
        "clear shift → where they go). Write for a small-business owner who "
        "has been burned by "
        "agencies or DIY tech. Use only facts and numbers from the brief — "
        "never invent statistics or outcomes. Never list features or "
        "framework names in the post itself.\n"
        if "post_blueprint" in signature_keys
        else ""
    )
    # Email campaigns follow the Visibility Era email formula — subject is the
    # hook, one point fully explained, one CTA. See PLATFORM_GUIDES["email"].
    email_hint = (
        "\nEmail structure (mandatory — Visibility Era email formula): the "
        "'subject' field IS the hook — names a situation the reader "
        "recognizes, creates a gap, never reveals the answer, under 60 chars, "
        "no clickbait. The 'content' body: one opening line that makes the "
        "reader feel seen → ONE point fully explained (never a list of tips) "
        "→ ONE CTA as a specific question or direction, max 2 lines. Every "
        "number must come from the brief — never invent statistics. Every "
        "line earns the next one. End the body with the sign-off '— "
        "cloudless.gr team'.\n"
        if request.platform == "email" and "email_formula" in signature_keys
        else ""
    )
    json_contract = (
        "subject, content, suggested_media (string or null)" if request.platform == "email" else "content, hashtags (array), suggested_media (string or null)"
    )
    if saved_template:
        # Replace variables in the user prompt template
        user_prompt = saved_template.user_prompt_template
        for var in saved_template.variables:
            placeholder = "{{" + var + "}}"
            if var == "topic":
                user_prompt = user_prompt.replace(placeholder, request.prompt)
            elif var == "platform":
                user_prompt = user_prompt.replace(placeholder, request.platform)
            elif var == "tone":
                user_prompt = user_prompt.replace(placeholder, request.tone)
            elif var == "brand":
                user_prompt = user_prompt.replace(placeholder, brand_context_str or "")
            elif var == "length":
                user_prompt = user_prompt.replace(placeholder, request.length)
        prompt = (
            f"{saved_template.system_prompt}\n\n{user_prompt}"
            f"{structure_hint}{email_hint}{pillar_section}{web_section}{doctrine_section}"
            f"\n\nReturn JSON with: {json_contract}"
        )
    else:
        prompt = f"""Write a {request.platform} post based on this prompt: "{request.prompt}"
{brand_section}{structure_hint}{email_hint}{pillar_section}{web_section}{doctrine_section}
Platform guidelines: {guide}
Tone: {request.tone}
Length: {request.length}
Include hashtags: {request.include_hashtags}
Include emojis: {request.include_emojis}

{PLAIN_ENGLISH_RULES}
{SOFIA_POST_SPEC}

HASHTAG RULES (critical for 2026 platform algorithms):
- Choose hashtags that are semantically relevant to the post content. A disconnect between
  text and hashtags harms distribution.
- Prefer niche and mid-tier hashtags (10K-500K posts) over mega-tags — they outperform 3:1
  on reach-to-engagement ratio because your content can actually compete there.
- Include one branded hashtag (e.g. #cloudless) when relevant.
- Never copy-paste the same hashtag block across posts — platforms penalize this as spam.
- Respect each platform's hashtag cap (see platform guidelines above).

Return JSON with: {json_contract}"""

    from app.services.content_guides import CONTENT_SCHEMA, EMAIL_SCHEMA

    schema = EMAIL_SCHEMA if request.platform == "email" else CONTENT_SCHEMA

    team_id_for_gen = team.id if team else None
    result = await call_inference(
        prompt,
        provider_name=request.provider,
        db=db,
        team_id=team_id_for_gen,
        schema=schema,
        model_override=request.model,
        platform=request.platform,
    )
    content = result.get("content", "")
    content = await rewrite_plain_english(
        content,
        provider_name=request.provider or "dmr",
        model=request.model or (None if (request.provider or "dmr") != "cloudflare" else CF_TEXT_FREE),
        db=db,
        team_id=team_id_for_gen,
        context=f"{request.platform} post",
    )

    # Score brand compliance if brand exists
    brand_compliance = None
    if team and brand_context_str and content:
        try:
            from app.services.brand_compliance import score_brand_compliance

            brand_compliance = await score_brand_compliance(
                content=content,
                brand=brand_dict,
                voice=voice_dict,
                platform=request.platform,
                provider_name=request.provider or "dmr",
                db=db,
                team_id=team.id,
            )
        except Exception:
            pass  # non-fatal — compliance scoring is best-effort

    # ── Quality pipeline: NLP + spellcheck + SEO + auto-improve ───────
    from app.services.quality_pipeline import apply_quality_pipeline

    raw_hashtags = result.get("hashtags", [])
    quality = await apply_quality_pipeline(
        content=content,
        platform=request.platform,
        hashtags=raw_hashtags,
        db=db,
        team_id=team.id if team else None,
        provider_name=request.provider or "dmr",
        model=request.model,
        target_score=90,
        max_iterations=2,
        topic=request.prompt,
        tone=request.tone,
    )

    # Index the final (post-quality-pipeline) content in chroma for future
    # dedup — fire-and-forget: the embed call is ~18s on the local DMR model
    # and doesn't affect the response. Bounded: pending index writes cap at
    # _MAX_PENDING_INDEX_TASKS so they can't queue unboundedly ahead of the
    # next request's awaited query_similar on the shared DMR slot; indexing
    # is best-effort and drops rather than stalls later drafts.
    if team and quality.content:
        _schedule_chroma_index(
            chroma_client.add_content(
                str(team.id),
                str(uuid.uuid4()),
                f"{request.platform}:{quality.content}",
            )
        )

    # Fabrication guard for emails — the small local models invent statistics
    # ("72% of similar cases") despite prompt guards. Any digit-token in the
    # output that isn't in the brief and isn't inside a URL/merge tag is
    # flagged so the UI can warn before the draft ships.
    warnings: list[str] = []
    subject_text = result.get("subject") or ""
    if request.platform == "email":
        brief_numbers = set(re.findall(r"\d+", original_prompt))
        scrubbed = re.sub(r"https?://\S+|\{\{[^}]+\}\}", "", subject_text + "\n" + quality.content)
        invented = sorted(set(re.findall(r"\d+", scrubbed)) - brief_numbers)
        if invented:
            warnings.append("AI-invented numbers not in your brief: " + ", ".join(invented) + " — review or remove before sending")

    return GenerateContentResponse(
        content=quality.content,
        hashtags=quality.hashtags,
        suggested_media=result.get("suggested_media"),
        subject=subject_text or None,
        warnings=warnings or None,
        brand_compliance=brand_compliance,
        seo_score=quality.seo_score or None,
        nlp_report=quality.nlp_report or None,
        quality=quality.to_dict(),
        pillar_id=str(pillar_obj.id) if pillar_obj else None,
        pillar_name=pillar_obj.name if pillar_obj else None,
        web_sources=web_sources or None,
    )


@router.get("/web-search")
async def ai_web_search(
    q: str,
    limit: int = 5,
    current_user: User = Depends(get_current_user),
):
    """Query the self-hosted SearXNG instance — used by content generation
    for live web grounding, and directly usable for ad-hoc research."""
    _ = current_user
    from app.services.web_search import web_search

    return {"query": q, "results": await web_search(q, limit)}


@router.post("/generate-hashtags", response_model=SuggestHashtagsResponse)
@router.post("/suggest-hashtags", response_model=SuggestHashtagsResponse)
async def suggest_hashtags(
    request: SuggestHashtagsRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # Platform-specific hashtag caps (2026 algorithm best practices).
    platform_caps: dict[str, int] = {
        "linkedin": 5,
        "twitter": 2,
        "instagram": 5,  # hard platform cap since December 2025
        "facebook": 3,
        "threads": 2,
        "tiktok": 5,
    }
    platform = (request.platform or "linkedin").lower()
    cap = platform_caps.get(platform, 5)
    requested = request.resolved_max()
    # Never exceed the platform cap, but allow fewer if the user asks for fewer.
    count = min(requested, cap)

    platform_context = {
        "linkedin": "LinkedIn — professional audience, 3-5 niche/mid-tier hashtags semantically relevant to the post content.",
        "twitter": "X/Twitter — 1-2 hashtags max, concise and topical.",
        "instagram": "Instagram — 3-5 hyper-relevant hashtags (hard 5-tag cap). Mix niche community, branded, and topic tags.",
        "facebook": "Facebook — 1-3 hashtags, community-focused.",
        "threads": "Threads — 0-2 hashtags, minimal.",
        "tiktok": "TikTok — 3-5 hashtags using a 3-tier mix: niche, mid-tier, and broad. Must match the caption topic.",
    }
    guide = platform_context.get(platform, platform_context["linkedin"])

    prompt = f"""Suggest {count} hashtags for this {platform} post.

Platform: {guide}

HASHTAG STRATEGY (2026 best practices):
- Choose hashtags semantically relevant to the post content. A disconnect between text and
  hashtags harms distribution on all platforms.
- Prefer niche and mid-tier hashtags (10K-500K posts) over mega-tags — they outperform 3:1
  on reach-to-engagement ratio because content can actually compete there.
- Include one branded hashtag (e.g. cloudless) when relevant.
- Do not include generic spam-like tags (e.g. #motivation, #love, #follow) unless directly
  relevant to the post topic.

Post content:
"{request.content}"

Return JSON with: hashtags (array of strings without #)"""

    schema = {
        "type": "object",
        "properties": {
            "hashtags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["hashtags"],
    }

    # Use the full inference chain (DMR-first with CF fallback) instead of
    # a single provider, so hashtag suggestions benefit from the same
    # provider fallback as content generation.
    result = await call_inference(prompt, provider_name="dmr", db=db, schema=schema, platform=request.platform)

    hashtags = [str(h).lstrip("#").strip() for h in result.get("hashtags") or [] if str(h).strip()]
    return SuggestHashtagsResponse(hashtags=hashtags[:count])


@router.post("/suggest-hashtags-tiered", response_model=SuggestHashtagsTieredResponse)
async def suggest_hashtags_tiered(
    request: SuggestHashtagsRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Suggest hashtags with three-tier strategy: safe, rising, niche.

    Inspired by PulseTag's three-tier approach:
    - **Safe**: high-volume, broad tags for baseline visibility
    - **Rising**: trending, mid-volume tags for current relevance
    - **Niche**: specific, low-competition tags for high-intent audiences

    Returns both a flat ``hashtags`` list (backwards compatible) and a
    ``tiers`` dict with classified tags.
    """
    platform_caps: dict[str, int] = {
        "linkedin": 5,
        "twitter": 2,
        "instagram": 5,
        "facebook": 3,
        "threads": 2,
        "tiktok": 5,
    }
    platform = (request.platform or "linkedin").lower()
    cap = platform_caps.get(platform, 5)
    count = min(request.resolved_max(), cap)

    prompt = f"""Suggest {count} hashtags for this {platform} post, classified into three tiers.

THREE-TIER HASHTAG STRATEGY:
- "safe": 1-2 high-volume, broad hashtags (1M+ posts) for baseline visibility
- "rising": 1-2 trending, mid-volume hashtags (100K-1M posts) for current relevance
- "niche": 1-2 specific, low-competition hashtags (<100K posts) for high-intent audiences

Rules:
- Hashtags must be semantically relevant to the post content
- Include one branded hashtag (e.g. cloudless) in the niche tier when relevant
- No generic spam tags (e.g. #motivation, #love, #follow)
- Total hashtags must not exceed {count}

Post content:
"{request.content}"

Return JSON with:
- "safe": array of {{"tag": "hashtag_without_#", "estimated_reach": "broad"}}
- "rising": array of {{"tag": "hashtag_without_#", "estimated_reach": "mid"}}
- "niche": array of {{"tag": "hashtag_without_#", "estimated_reach": "low"}}"""

    schema = {
        "type": "object",
        "properties": {
            "safe": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "tag": {"type": "string"},
                        "estimated_reach": {"type": "string"},
                    },
                    "required": ["tag", "estimated_reach"],
                },
            },
            "rising": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "tag": {"type": "string"},
                        "estimated_reach": {"type": "string"},
                    },
                    "required": ["tag", "estimated_reach"],
                },
            },
            "niche": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "tag": {"type": "string"},
                        "estimated_reach": {"type": "string"},
                    },
                    "required": ["tag", "estimated_reach"],
                },
            },
        },
        "required": ["safe", "rising", "niche"],
    }

    result = await call_inference(prompt, provider_name="dmr", db=db, schema=schema, platform=platform)

    tiers: dict[str, list[HashtagTier]] = {"safe": [], "rising": [], "niche": []}
    flat: list[str] = []

    for tier_name in ("safe", "rising", "niche"):
        for item in result.get(tier_name) or []:
            tag = str(item.get("tag", "")).lstrip("#").strip()
            if not tag:
                continue
            reach = str(item.get("estimated_reach", "")).strip()
            tiers[tier_name].append(HashtagTier(tag=tag, tier=tier_name, estimated_reach=reach))
            flat.append(tag)

    return SuggestHashtagsTieredResponse(
        hashtags=flat[:count],
        tiers=tiers,
        strategy=f"Three-tier: {len(tiers['safe'])} safe + {len(tiers['rising'])} rising + {len(tiers['niche'])} niche",
    )


@router.post("/best-time-to-post", response_model=BestTimeResponse)
async def best_time_to_post(
    request: BestTimeRequest,
    team_id: TeamId,
    current_user: User = Depends(get_current_user),
    db=Depends(get_db),
):
    """Analyze historical engagement data to recommend best posting times.

    Uses the post's published_at (joined through PostAnalyticsSnapshot.post_id)
    bucketed by day-of-week and hour, weighted by each post's max
    engagement_rate. Falls back to platform defaults when fewer than 10
    published posts have analytics. NOTE: snapshot captured_at is the sync
    cron time — it must not be used to bucket engagement.
    """
    from app.models.analytics import PostAnalyticsSnapshot
    from app.services.linkedin_ai import rank_best_time_windows

    result = await db.execute(
        select(SocialAccount).where(
            SocialAccount.id == request.account_id,
            SocialAccount.team_id == team_id,
        )
    )
    account = result.scalar_one_or_none()
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")

    # Max engagement_rate per published post for this account
    samples_result = await db.execute(
        select(Post.published_at, func.max(PostAnalyticsSnapshot.engagement_rate))
        .join(PostAnalyticsSnapshot, PostAnalyticsSnapshot.post_id == Post.id)
        .where(
            PostAnalyticsSnapshot.social_account_id == account.id,
            PostAnalyticsSnapshot.team_id == team_id,
            Post.published_at.is_not(None),
            # Repost cards carry the original author's counters — exclude
            # them so they don't skew the window ranking.
            PostAnalyticsSnapshot.raw["is_repost"].astext.is_distinct_from("true"),
        )
        .group_by(Post.id, Post.published_at)
    )
    samples = [(published_at, rate) for published_at, rate in samples_result.all() if published_at is not None]

    # Platform defaults (used when insufficient data)
    platform_defaults = {
        "linkedin": [
            {"day": "Tuesday", "time": "09:00", "timezone": "Europe/Athens"},
            {"day": "Wednesday", "time": "09:00", "timezone": "Europe/Athens"},
            {"day": "Thursday", "time": "09:00", "timezone": "Europe/Athens"},
        ],
        "twitter": [
            {"day": "Monday", "time": "12:00", "timezone": "Europe/Athens"},
            {"day": "Wednesday", "time": "15:00", "timezone": "Europe/Athens"},
            {"day": "Friday", "time": "12:00", "timezone": "Europe/Athens"},
        ],
        "instagram": [
            {"day": "Monday", "time": "11:00", "timezone": "Europe/Athens"},
            {"day": "Wednesday", "time": "11:00", "timezone": "Europe/Athens"},
            {"day": "Friday", "time": "10:00", "timezone": "Europe/Athens"},
        ],
        "facebook": [
            {"day": "Tuesday", "time": "10:00", "timezone": "Europe/Athens"},
            {"day": "Thursday", "time": "10:00", "timezone": "Europe/Athens"},
            {"day": "Saturday", "time": "09:00", "timezone": "Europe/Athens"},
        ],
        "threads": [
            {"day": "Monday", "time": "11:00", "timezone": "Europe/Athens"},
            {"day": "Wednesday", "time": "12:00", "timezone": "Europe/Athens"},
            {"day": "Friday", "time": "10:00", "timezone": "Europe/Athens"},
        ],
        "tiktok": [
            {"day": "Tuesday", "time": "14:00", "timezone": "Europe/Athens"},
            {"day": "Thursday", "time": "16:00", "timezone": "Europe/Athens"},
            {"day": "Sunday", "time": "13:00", "timezone": "Europe/Athens"},
        ],
    }

    best_times = rank_best_time_windows(samples, "Europe/Athens")
    if not best_times:
        defaults = platform_defaults.get(account.platform, platform_defaults["linkedin"])
        return BestTimeResponse(best_times=defaults, posts_analyzed=len(samples))

    return BestTimeResponse(
        best_times=best_times,
        source="analytics",
        posts_analyzed=len(samples),
    )


@router.post("/improve-content", response_model=ImproveContentResponse)
async def improve_content(request: ImproveContentRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    prompt = f"""Improve this {request.platform} post for {request.resolved_goal()}:

Original: "{request.content}"

Also rewrite into plain everyday English so non-experts understand it. Avoid jargon and buzzwords.
Keep the meaning. Prefer short sentences and common words.

Return JSON with: improved_content (string), changes (array of strings describing what was changed)"""

    schema = {
        "type": "object",
        "properties": {
            "improved_content": {"type": "string"},
            "changes": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["improved_content", "changes"],
    }

    team = await db.get(Team, team_id)

    from app.services.brand_compliance import load_brand_context

    _, _, brand_context = await load_brand_context(db, team.id if team else None)

    result = await call_inference(
        prompt,
        provider_name="dmr",
        schema=schema,
        platform=request.platform,
        brand_context=brand_context or None,
    )
    improved = result.get("improved_content", request.content)

    # ── Quality pipeline: spellcheck + NLP + SEO + auto-improve ───────
    from app.services.quality_pipeline import apply_quality_pipeline

    quality = await apply_quality_pipeline(
        content=improved,
        platform=request.platform,
        hashtags=[],
        db=db,
        team_id=team.id if team else None,
        provider_name="dmr",
        target_score=90,
        max_iterations=2,
    )

    return ImproveContentResponse(
        improved_content=quality.content,
        changes=result.get("changes", []),
        seo_score=quality.seo_score or None,
        nlp_report=quality.nlp_report or None,
        quality=quality.to_dict() if quality.improved else None,
    )


@router.post("/generate-workflow", response_model=GenerateWorkflowResponse)
async def generate_workflow(request: GenerateWorkflowRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db=Depends(get_db)):
    # Parse intent from prompt using Ollama
    intent_prompt = f"""Analyze this prompt and extract the workflow intent:

Prompt: "{request.prompt}"

Return JSON with:
- intent: (portfolio, announcement, thread, carousel, video, blog_to_social, content_repurpose, custom)
- platforms: array of platforms (linkedin, twitter, instagram, facebook, threads)
- needs_image: boolean
- needs_scheduling: boolean
- schedule_hint: string or null
- data_sources: array (github, notion, rss, url, manual, none)
- complexity: (simple, medium, complex)"""

    schema = {
        "type": "object",
        "properties": {
            "intent": {"type": "string"},
            "platforms": {"type": "array", "items": {"type": "string"}},
            "needs_image": {"type": "boolean"},
            "needs_scheduling": {"type": "boolean"},
            "schedule_hint": {"type": ["string", "null"]},
            "data_sources": {"type": "array", "items": {"type": "string"}},
            "complexity": {"type": "string"},
        },
        "required": ["intent", "platforms", "needs_image", "needs_scheduling", "schedule_hint", "data_sources", "complexity"],
    }

    intent = await call_inference(intent_prompt, provider_name="dmr", schema=schema)

    team = await db.get(Team, team_id)

    # Find matching template
    template = None
    if request.template_id:
        result = await db.execute(
            select(PromptTemplate).where(
                PromptTemplate.id == request.template_id,
                or_(
                    PromptTemplate.team_id == (team.id if team else uuid.UUID(int=0)),
                    PromptTemplate.is_public,
                ),
            )
        )
        template = result.scalar_one_or_none()
    else:
        # Search for template by category
        result = await db.execute(select(PromptTemplate).where(PromptTemplate.category == intent.get("intent"), PromptTemplate.is_public).limit(1))
        template = result.scalar_one_or_none()

    # Build n8n workflow based on intent
    workflow = await _build_workflow_from_intent(intent, template)

    variables_used = {}
    if template:
        import re

        vars_found = re.findall(r"{{(\w+)}}", template.prompt_template)
        for var in vars_found:
            variables_used[var] = f"<{var}>"

    # Save generated workflow
    gen_workflow = GeneratedWorkflow(
        team_id=team.id if team else uuid.uuid4(),
        user_id=current_user.id,
        prompt_text=request.prompt,
        n8n_workflow_json=workflow,
        template_id=template.id if template else None,
        variables_used=variables_used,
    )
    db.add(gen_workflow)
    await db.commit()

    return GenerateWorkflowResponse(
        n8n_workflow_json=workflow,
        variables_used=variables_used,
        template_id=template.id if template else None,
    )


async def _build_workflow_from_intent(intent: dict, template: PromptTemplate | None) -> dict:
    """Build n8n workflow JSON from parsed intent."""
    if template:
        workflow = template.n8n_workflow_json.copy()
        workflow["name"] = f"AI Generated: {intent.get('intent', 'custom')}"
        return workflow

    # Build basic workflow structure
    nodes = [
        {
            "name": "Start",
            "type": "n8n-nodes-base.start",
            "typeVersion": 1,
            "position": [250, 300],
        }
    ]
    connections = {}

    node_y = 300

    # Add data source node if needed
    if "github" in intent.get("data_sources", []):
        node_y += 100
        nodes.append(
            {
                "name": "GitHub Trigger",
                "type": "n8n-nodes-base.github",
                "typeVersion": 1,
                "position": [250, node_y],
                "parameters": {
                    "event": "push",
                    "repository": "={{$workflow.variables.github_repo}}",
                },
            }
        )

    # Add LLM processing node (always needed — content generation is core)
    node_y += 100
    nodes.append(
        {
            "name": "Process Content",
            "type": "n8n-nodes-base.httpRequest",
            "typeVersion": 1,
            "position": [250, node_y],
            "parameters": {
                "url": f"{settings.DMR_URL}/chat/completions",
                "method": "POST",
                "jsonParameters": True,
                "options": {
                    "model": settings.DMR_TEXT_MODEL,
                    "prompt": "Process: {{ $json.content }}",
                    "format": "json",
                },
            },
        }
    )

    # Add image generation if needed (via social-api Cloudflare Workers AI)
    if intent.get("needs_image"):
        node_y += 100
        nodes.append(
            {
                "name": "Generate Image",
                "type": "n8n-nodes-base.httpRequest",
                "typeVersion": 1,
                "position": [250, node_y],
                "parameters": {
                    "url": "={{ ($env.SOCIAL_API_URL || 'http://social-api:8000') + '/api/v1/ai/generate-image' }}",
                    "method": "POST",
                    "jsonParameters": True,
                    "options": {
                        "prompt": "{{ $json.prompt || $json.content }}",
                        "provider": "cloudflare",
                    },
                },
            }
        )

    # Add platform posting nodes
    for i, platform in enumerate(intent.get("platforms", ["linkedin"])):
        node_y += 100
        nodes.append(
            {
                "name": f"Post to {platform.title()}",
                "type": f"n8n-nodes-base.{platform}",
                "typeVersion": 1,
                "position": [500 + i * 200, node_y],
                "parameters": {
                    "operation": "post",
                    "text": "={{$json.content}}",
                },
            }
        )

    # Add scheduling if needed
    if intent.get("needs_scheduling"):
        node_y += 100
        nodes.append(
            {
                "name": "Schedule",
                "type": "n8n-nodes-base.cron",
                "typeVersion": 1,
                "position": [250, node_y],
                "parameters": {
                    "triggerTimes": {
                        "item": [
                            {
                                "hour": 9,
                                "minute": 0,
                            }
                        ]
                    },
                },
            }
        )

    return {
        "name": f"AI Generated: {intent.get('intent', 'custom')}",
        "nodes": nodes,
        "connections": connections,
        "settings": {"executionOrder": "v1"},
    }


async def _recent_published_captions(db: AsyncSession, team_id: uuid.UUID, platform: str, *, limit: int = 15) -> list[str]:
    """Full publish-text of the team's most recent published posts on a
    platform — used both to steer generation away from already-told
    stories and as the comparison set for the duplicate gate."""
    from app.services.publishing import _build_post_text

    rows = (
        (
            await db.execute(
                select(Post)
                .join(PostTarget, PostTarget.post_id == Post.id)
                .join(SocialAccount, SocialAccount.id == PostTarget.social_account_id)
                .where(
                    Post.team_id == team_id,
                    Post.status == PostStatus.PUBLISHED,
                    PostTarget.status == "published",
                    SocialAccount.platform == platform,
                )
                .order_by(Post.published_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [_build_post_text(p, platform) for p in rows]


@router.post("/generate-carousel", response_model=GenerateCarouselResponse)
async def generate_carousel(
    request: GenerateCarouselRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    # Check chroma for similar existing carousel content before generating
    team = await db.get(Team, team_id)
    if team:
        await check_quota("ai_calls_per_month", team.id, db)
        similar = await chroma_client.query_similar(str(team.id), request.topic, n_results=3)
        if similar:
            # Surface similar content in prompt so AI can differentiate
            request = request.model_copy(update={"topic": f"{request.topic}\n\n[Note: avoid repeating these similar carousels: {similar[:2]}]"})
        # Steer away from stories already published on this platform —
        # the publish worker refuses near-identical captions anyway, so
        # generating them just burns a full FLUX render batch before the
        # duplicate guard trips (5 skipped LinkedIn posts, 2026-10-16).
        recent = await _recent_published_captions(db, team.id, request.platform)
        if recent:
            avoid = "; ".join((c or "").strip().split("\n", 1)[0][:80] for c in recent[:15] if c)
            request = request.model_copy(
                update={"topic": (f"{request.topic}\n\n[Do NOT retell or repackage these recently published stories — pick a fresh angle: {avoid}]")}
            )

    platform_guides = {
        "linkedin": "LinkedIn audience. Each slide delivers one clear idea in plain English.",
        "instagram": "Instagram visual storytelling. Short, punchy, easy words.",
    }
    guide = platform_guides.get(request.platform, platform_guides["linkedin"])
    num = max(3, min(10, request.num_slides))
    include_cta = request.include_cta

    from app.services.plain_english import PLAIN_ENGLISH_RULES, run_nlp_check_and_fix

    prompt = f"""Create a {num}-slide infographic carousel about: "{request.topic}"

Platform: {request.platform} — {guide}
Tone: {request.tone} (still use plain everyday English)
{"The last slide should be a strong CTA (call to action)." if include_cta else ""}

{PLAIN_ENGLISH_RULES}

Slide types to use:
- "cover": First slide — bold title + short subtitle
- "content": Main points — headline + 1-2 short sentences
- "stat": A striking statistic or fact — short number/stat as highlight, brief context as body
- "cta": Last slide — clear next step in simple words

Return JSON with:
- slides: array of exactly {num} objects, each with: title (string, plain English), body (string, max 100 chars, plain English),
  highlight (string or null, used for stats/key numbers), slide_type (cover|content|stat|cta)
- suggested_caption: a complete post caption (with line breaks) in plain English
- hashtags: array of 5-8 relevant hashtags (without #)"""

    schema = {
        "type": "object",
        "properties": {
            "slides": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                        "highlight": {"type": ["string", "null"]},
                        "slide_type": {"type": "string"},
                    },
                    "required": ["title", "body", "slide_type"],
                },
            },
            "suggested_caption": {"type": "string"},
            "hashtags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["slides", "suggested_caption", "hashtags"],
    }

    import httpx as _httpx

    from app.services.brand_compliance import load_brand_context

    _, _, brand_context_str = await load_brand_context(db, team.id if team else None)

    try:
        result = await call_inference(
            prompt,
            provider_name=request.provider,
            db=db,
            team_id=team_id,
            schema=schema,
            model_override=request.model,
            platform=request.platform,
            brand_context=brand_context_str or None,
        )
    except HTTPException:
        raise
    except _httpx.ReadTimeout:
        raise HTTPException(
            status_code=504,
            detail=(
                f"The AI provider timed out (300s). '{request.provider}' reasoning models can be "
                "slow for long prompts — try switching to a faster model like meta/llama-3.1-70b-instruct."
            ),
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Inference error: {exc}")

    # NLP checker + fixer: flag jargon / hard sentences, then rewrite to plain English
    cleaned_slides, cleaned_caption, _nlp_report = await run_nlp_check_and_fix(
        slides=list(result.get("slides") or []),
        caption=result.get("suggested_caption", ""),
        provider_name=request.provider or "dmr",
        model=request.model or (CF_TEXT_FREE if (request.provider or "dmr") == "cloudflare" else None),
        db=db,
        team_id=team_id,
        force_fix=True,
    )

    slides = [
        CarouselSlide(
            title=s.get("title", ""),
            body=s.get("body", ""),
            highlight=s.get("highlight"),
            slide_type=s.get("slide_type", "content"),
        )
        for s in cleaned_slides
    ]

    # ── Spellcheck the caption + SEO scoring ───────────────────────────
    from app.services import seo as _seo_service
    from app.services.spellcheck import auto_correct as _auto_correct

    raw_hashtags = result.get("hashtags", [])
    try:
        cleaned_caption = await _auto_correct(cleaned_caption)
    except Exception:
        pass  # spellcheck is advisory

    # SEO scoring on caption + hashtags
    seo_score = None
    try:
        full_text = cleaned_caption
        if raw_hashtags:
            tag_str = " ".join(f"#{h.lstrip('#')}" for h in raw_hashtags)
            full_text = f"{full_text}\n\n{tag_str}"
        seo_result = await _seo_service.analyze_seo(
            text=full_text,
            platform=request.platform,
            db=db,
            team_id=team_id,
        )
        seo_score = seo_result.get("score", {})
    except Exception:
        pass  # SEO is advisory

    # Index generated carousel content in chroma for future dedup
    if team and cleaned_slides:
        carousel_content = f"CAROUSEL:{request.platform}:{request.topic}:" + "|".join([s.get("title", "") for s in cleaned_slides])
        await chroma_client.add_content(
            str(team.id),
            str(uuid.uuid4()),
            carousel_content,
        )

    return GenerateCarouselResponse(
        slides=slides,
        suggested_caption=cleaned_caption,
        hashtags=raw_hashtags,
        seo_score=seo_score,
        nlp_report=_nlp_report.to_dict() if hasattr(_nlp_report, "to_dict") else None,
    )


class CarouselPipelineSlideResult(BaseModel):
    slide_type: str
    title: str
    body: str
    highlight: str | None = None
    image_prompt: str
    enhance_prompt: str
    media_id: uuid.UUID | None = None
    storage_path: str | None = None


class GenerateCarouselPipelineRequest(BaseModel):
    topic: str
    num_slides: int = 7
    platform: str = "linkedin"
    tone: str = "professional"
    include_cta: bool = True
    text_model: str = CF_TEXT_FREE
    txt2img_model: str = CF_TXT2IMG_FREE


class GenerateCarouselPipelineResponse(BaseModel):
    slides: list[CarouselPipelineSlideResult]
    suggested_caption: str
    hashtags: list[str]
    media_ids: list[uuid.UUID]
    models: dict
    nlp_report: dict = {}
    seo_score: dict | None = None
    sofia_score: int | None = None


@router.post("/generate-carousel-pipeline", response_model=GenerateCarouselPipelineResponse)
async def generate_carousel_pipeline(
    request: GenerateCarouselPipelineRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """CF-only carousel pipeline:

    1. LLM slide copy
    2. NLP checker + plain-English fixer
    3. FLUX schnell txt2img background generation
    4. Branded slide compose (PIL text render over the background)
    5. Persist to media library
    """
    import base64
    import io

    from PIL import Image

    from app.services.carousel_pipeline import compose_branded_slide
    from app.services.plain_english import run_nlp_check_and_fix

    team = await db.get(Team, team_id)
    if not team:
        raise HTTPException(status_code=400, detail="No team found")

    async def _produce_copy(extra_note: str = ""):
        # 1) Slide copy via Cloudflare LLM (also runs NLP inside generate_carousel)
        copy = await generate_carousel(
            GenerateCarouselRequest(
                topic=request.topic + extra_note,
                num_slides=request.num_slides,
                platform=request.platform,
                tone=request.tone,
                include_cta=request.include_cta,
                provider="dmr",
                model=request.text_model,
            ),
            team_id=team_id,
            current_user=current_user,
            db=db,
        )

        # 2) Explicit NLP checker + fixer stage (always)
        slide_dicts = [
            {
                "slide_type": s.slide_type,
                "title": s.title,
                "body": s.body,
                "highlight": s.highlight,
            }
            for s in copy.slides
        ]
        cleaned = await run_nlp_check_and_fix(
            slides=slide_dicts,
            caption=copy.suggested_caption,
            provider_name="dmr",
            model=request.text_model,
            db=db,
            team_id=team.id,
            force_fix=True,
            allow_fallback=True,
        )
        return copy, *cleaned

    from app.services.duplicate_detector import is_duplicate as _is_dup

    recent_caps = await _recent_published_captions(db, team.id, request.platform)
    cleaned_slides = cleaned_caption = nlp_report = copy = None
    for attempt in range(2):
        copy, cleaned_slides, cleaned_caption, nlp_report = await _produce_copy(
            extra_note=""
            if attempt == 0
            else ("\n\n[STRICT: your previous caption was refused as a duplicate of a recently published post — choose a DIFFERENT story/angle.]")
        )
        logger.info(f"[carousel-pipeline] nlp {nlp_report.to_dict()}")
        if not any(_is_dup(cleaned_caption, c, threshold=0.48) for c in recent_caps):
            break
        logger.warning(
            "[carousel-pipeline] generated caption duplicates a published post — retrying"
            if attempt == 0
            else "[carousel-pipeline] caption still duplicates a published post — refusing"
        )
    else:
        raise HTTPException(
            status_code=409,
            detail="Generated caption duplicates a recently published post — refusing before media render. Change the topic or wait.",
        )

    media_ids: list[uuid.UUID] = []
    slide_results: list[CarouselPipelineSlideResult] = []

    for i, slide in enumerate(cleaned_slides):
        title = slide.get("title") or ""
        body = slide.get("body") or ""
        visual = (
            f"LinkedIn carousel background for slide about '{title}'. "
            f"{body}. Dark navy abstract tech aesthetic, cyan and soft orange accents, "
            f"clean modern composition, square 1:1, no readable text, no logos, no watermark."
        )
        enhance = (
            f"Enhance quality and content of this LinkedIn carousel background about '{title}'. "
            f"Sharper details, richer cyan/orange lighting on dark navy, professional polish, "
            f"stronger visual metaphor for: {body}. No text, no logos."
        )
        logger.info(f"[carousel-pipeline] slide {i + 1}/{len(cleaned_slides)} txt2img")
        bg_img = None
        try:
            pipe = await _call_cf_image_pipeline(
                prompt=visual,
                enhance_prompt=enhance,
                txt2img_model=request.txt2img_model,
                allow_fallback=False,
            )
            bg_img = Image.open(io.BytesIO(base64.b64decode(pipe["image_base64"]))).convert("RGB")
        except Exception as e:
            # Textless-background failures must not kill the carousel —
            # compose_branded_slide renders the brand canvas without a photo bg.
            logger.warning(f"[carousel-pipeline] slide {i + 1} bg failed, using brand canvas: {e}")

        # Persist the *composed* branded slide (title/body rendered via PIL) —
        # never the raw txt2img background, or slides ship without any text.
        slide_img = compose_branded_slide(
            bg_img,
            index=i,
            total=len(cleaned_slides),
            slide_type=slide.get("slide_type") or "content",
            title=title,
            body=body,
            highlight=slide.get("highlight"),
        )
        buf = io.BytesIO()
        slide_img.save(buf, format="JPEG", quality=92)
        asset = await persist_generated_image(
            db,
            team_id=team.id,
            user_id=current_user.id,
            image_bytes=buf.getvalue(),
            prompt=f"carousel-pipeline:{title}",
            source="cf-carousel-pipeline",
            max_edge=0,
        )
        media_ids.append(asset.id)
        slide_results.append(
            CarouselPipelineSlideResult(
                slide_type=slide.get("slide_type") or "content",
                title=title,
                body=body,
                highlight=slide.get("highlight"),
                image_prompt=visual,
                enhance_prompt=enhance,
                media_id=asset.id,
                storage_path=asset.storage_path,
            )
        )
    try:
        from app.services.media_quality import apply_media_quality, persist_media_quality_metadata

        # Build combined text from all slides
        slide_texts = []
        for slide in cleaned_slides:
            if slide.get("title"):
                slide_texts.append(slide["title"])
            if slide.get("body"):
                slide_texts.append(slide["body"])
            if slide.get("highlight"):
                slide_texts.append(slide["highlight"])
        combined_text = " ".join(slide_texts) + " " + (cleaned_caption or "")

        for asset_id in media_ids:
            asset = await db.get(MediaAsset, asset_id)
            if asset:
                quality_result = await apply_media_quality(
                    caption=combined_text,
                    alt_text=copy.suggested_caption or "",
                    tags=["carousel", request.platform, f"slides:{len(cleaned_slides)}"],
                    platform=request.platform,
                    db=db,
                    team_id=team.id,
                    provider_name="dmr",
                    run_nlp=True,
                    run_spellcheck=True,
                    run_seo=True,
                )
                await persist_media_quality_metadata(asset, quality_result, db)
                logger.info(f"[carousel-pipeline] Quality metadata persisted to slide asset {asset_id}")
    except Exception as exc:
        logger.warning(f"[carousel-pipeline] Quality metadata persistence failed (non-fatal): {exc}")

    # ── Spellcheck the caption + SEO scoring ───────────────────────────
    from app.services import seo as _seo_service
    from app.services.spellcheck import auto_correct as _auto_correct

    try:
        cleaned_caption = await _auto_correct(cleaned_caption)
    except Exception:
        pass  # spellcheck is advisory

    seo_score = None
    full_text = cleaned_caption
    if copy.hashtags:
        tag_str = " ".join(f"#{h.lstrip('#')}" for h in copy.hashtags)
        full_text = f"{full_text}\n\n{tag_str}"
    for attempt in (1, 2):
        try:
            seo_result = await _seo_service.analyze_seo(
                text=full_text,
                platform=request.platform,
                db=db,
                team_id=team.id,
            )
            seo_score = seo_result.get("score", {})
            break
        except Exception as exc:
            if attempt == 2:
                logger.warning(f"[carousel-pipeline] SEO scoring failed after retry: {exc}")

    # ── Sofia scoring on the final caption + hashtags ────────────────────
    sofia_score = None
    try:
        full_caption_for_sofia = cleaned_caption
        if copy.hashtags:
            tag_str = " ".join(f"#{h.lstrip('#')}" for h in copy.hashtags)
            full_caption_for_sofia = f"{full_caption_for_sofia}\n\n{tag_str}"
        full_caption_for_sofia = await _auto_correct(full_caption_for_sofia)
        sofia_score, _sofia_issues = sofia_nlp_score(full_caption_for_sofia)
        logger.info(f"[carousel-pipeline] Sofia score: {sofia_score}/100")
    except Exception as exc:
        logger.warning(f"[carousel-pipeline] Sofia scoring failed (non-fatal): {exc}")

    pipeline_response = GenerateCarouselPipelineResponse(
        slides=slide_results,
        suggested_caption=cleaned_caption,
        hashtags=copy.hashtags,
        media_ids=media_ids,
        models={
            "text": request.text_model,
            "txt2img": request.txt2img_model,
            "nlp": "plain-english-check-fix",
            "spellcheck": "languagetool",
            "seo": "platform-scored",
        },
        nlp_report=nlp_report.to_dict(),
        seo_score=seo_score,
        sofia_score=sofia_score,
    )

    # Auto-save successful generation as a reusable workflow template
    if media_ids and team:
        try:
            await _save_generation_template(
                db=db,
                team=team,
                user=current_user,
                name=f"Carousel: {request.topic[:60]}",
                category="carousel",
                prompt_template=request.topic,
                settings={
                    "type": "carousel",
                    "platform": request.platform,
                    "num_slides": request.num_slides,
                    "tone": request.tone,
                    "text_model": request.text_model,
                    "txt2img_model": request.txt2img_model,
                    "slide_count": len(slide_results),
                },
                tags=["carousel", "auto-saved", request.platform],
            )
        except Exception:
            pass

    return pipeline_response


class RunCarouselAndPublishRequest(BaseModel):
    topic: str = "How cloudless.gr helps teams ship serverless apps without managing servers"
    num_slides: int = 7
    tone: str = "clear and friendly"
    include_cta: bool = True
    text_model: str = CF_TEXT_FREE
    text_provider: str = "dmr"  # DMR primary for copy; CF Workers AI fallback
    txt2img_model: str = CF_TXT2IMG_FREE
    target_account_id: str | None = None
    publish: bool = True
    wait_for_publish: bool = False
    custom_slides: list[dict] | None = None  # override AI-generated copy with exact slide content
    custom_caption: str | None = None  # override AI-generated caption
    custom_hashtags: list[str] | None = None  # override AI-generated hashtags


@router.post("/run-carousel-and-publish")
async def run_carousel_and_publish(
    request: RunCarouselAndPublishRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """n8n-friendly full pipeline: copy → NLP → CF images → brand → post → LinkedIn org.

    Intended for the Cloudless n8n schedule/webhook workflow.
    """
    from app.services.carousel_pipeline import run_cloudless_carousel_pipeline

    team = await db.get(Team, team_id)
    if not team:
        raise HTTPException(status_code=400, detail="No team found")

    result = await run_cloudless_carousel_pipeline(
        db=db,
        user=current_user,
        team=team,
        topic=request.topic,
        num_slides=request.num_slides,
        tone=request.tone,
        include_cta=request.include_cta,
        text_model=request.text_model,
        text_provider=request.text_provider,
        txt2img_model=request.txt2img_model,
        target_account_id=request.target_account_id,
        publish=request.publish,
        wait_for_publish=request.wait_for_publish,
        custom_slides=request.custom_slides,
        custom_caption=request.custom_caption,
        custom_hashtags=request.custom_hashtags,
    )

    # Auto-save successful run as a reusable workflow template
    try:
        await _save_generation_template(
            db=db,
            team=team,
            user=current_user,
            name=f"Carousel: {request.topic[:60]}",
            category="carousel",
            prompt_template=request.topic,
            settings={
                "type": "carousel",
                "platform": "linkedin",
                "num_slides": request.num_slides,
                "tone": request.tone,
                "text_model": request.text_model,
                "txt2img_model": request.txt2img_model,
            },
            tags=["carousel", "auto-saved"],
        )
    except Exception:
        pass  # never fail the main response

    return result


# ── Generation template helpers ───────────────────────────────────────────────


class SaveGenerationTemplateRequest(BaseModel):
    name: str
    category: str = "generation"
    prompt_template: str
    settings: dict = {}
    tags: list[str] = []
    is_public: bool = False


class SaveGenerationTemplateResponse(BaseModel):
    id: uuid.UUID
    name: str
    category: str | None
    tags: list[str]
    created_at: datetime


async def _save_generation_template(
    *,
    db: AsyncSession,
    team,
    user,
    name: str,
    category: str,
    prompt_template: str,
    settings: dict,
    tags: list[str],
    is_public: bool = False,
) -> PromptTemplate:
    """Upsert a PromptTemplate with the generation settings (idempotent by name+team)."""
    existing = await db.execute(
        select(PromptTemplate).where(
            PromptTemplate.team_id == team.id,
            PromptTemplate.name == name,
        )
    )
    tmpl = existing.scalar_one_or_none()
    if tmpl:
        tmpl.n8n_workflow_json = settings
        tmpl.tags = tags
    else:
        tmpl = PromptTemplate(
            team_id=team.id,
            user_id=user.id,
            name=name,
            description=f"Auto-saved from successful {category} generation",
            prompt_template=prompt_template,
            n8n_workflow_json=settings,
            category=category,
            tags=tags,
            is_public=is_public,
        )
        db.add(tmpl)
    await db.commit()
    await db.refresh(tmpl)
    assert tmpl is not None
    return tmpl


@router.post("/save-generation-template", response_model=SaveGenerationTemplateResponse)
async def save_generation_template(
    request: SaveGenerationTemplateRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """Save a successful generation run as a reusable template in the Workflows page."""
    team = await db.get(Team, team_id)
    if not team:
        raise HTTPException(status_code=400, detail="No team found")

    tmpl = await _save_generation_template(
        db=db,
        team=team,
        user=current_user,
        name=request.name,
        category=request.category,
        prompt_template=request.prompt_template,
        settings=request.settings,
        tags=request.tags,
        is_public=request.is_public,
    )
    return SaveGenerationTemplateResponse(
        id=tmpl.id,
        name=tmpl.name,
        category=tmpl.category,
        tags=tmpl.tags,
        created_at=tmpl.created_at,
    )


@router.get("/workflow-config/{content_type}")
async def get_workflow_config(
    content_type: str,
    current_user: User = Depends(get_current_user),
):
    """Return the auto-selected model config for a given content type."""
    config = CONTENT_WORKFLOW_CONFIGS.get(content_type)
    if not config:
        raise HTTPException(status_code=404, detail=f"No workflow config for content type: {content_type}")
    return config


class SpellcheckMatch(BaseModel):
    message: str
    offset: int
    length: int
    replacements: list[str]
    rule_id: str
    context: str


class SpellcheckRequest(BaseModel):
    text: str
    language: str = "en-US"


class SpellcheckResponse(BaseModel):
    matches: list[SpellcheckMatch]
    language: str


@router.post("/spellcheck", response_model=SpellcheckResponse)
async def spellcheck(
    request: SpellcheckRequest,
    current_user: User = Depends(get_current_user),
):
    """Check spelling and grammar via the self-hosted LanguageTool service."""
    if not request.text.strip():
        return SpellcheckResponse(matches=[], language=request.language)

    lt_url = settings.LANGUAGETOOL_URL.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{lt_url}/v2/check",
                data={"text": request.text, "language": request.language},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=502, detail=f"LanguageTool error: {exc.response.status_code}")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="LanguageTool service unreachable — is it running?")

    data = resp.json()
    matches = []
    for m in data.get("matches", []):
        matches.append(
            SpellcheckMatch(
                message=m.get("message", ""),
                offset=m.get("offset", 0),
                length=m.get("length", 0),
                replacements=[r["value"] for r in m.get("replacements", [])[:5]],
                rule_id=m.get("rule", {}).get("id", ""),
                context=m.get("context", {}).get("text", ""),
            )
        )

    return SpellcheckResponse(matches=matches, language=request.language)


@router.post("/seed-default-workflows")
async def seed_default_workflows(team_id: TeamId, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Upsert one default PromptTemplate per content type so Workflows page shows them."""
    team = await db.get(Team, team_id)
    if not team:
        raise HTTPException(status_code=400, detail="No team found")

    # Delete ALL existing default templates for this team first (handles duplicates
    # created by parallel calls from React Strict Mode double-invocation).
    await db.execute(
        delete(PromptTemplate).where(
            PromptTemplate.team_id == team.id,
            PromptTemplate.name.like("[Default]%"),
        )
    )
    await db.flush()

    seeded: list[str] = []
    for content_type, config in CONTENT_WORKFLOW_CONFIGS.items():
        template_name = f"[Default] {config['name']}"
        primary_model = config.get("text_model") or config.get("txt2img_model", "")
        prompt_text = (
            f"Default {content_type} workflow. "
            f"Primary model: {primary_model}. "
            f"Fallback: {config.get('hf_text_fallback') or config.get('hf_txt2img_fallback', 'HF free tier')}."
        )
        db.add(
            PromptTemplate(
                id=str(uuid.uuid4()),
                name=template_name,
                description=config["description"],
                prompt_template=prompt_text,
                category=content_type,
                tags=[content_type, "default", "auto"],
                is_public=False,
                team_id=team.id,
                n8n_workflow_json=config,
            )
        )
        seeded.append(template_name)

    await db.commit()
    return {"seeded": seeded}


# ===========================================================================
# DMR (Docker Model Runner) management endpoints
# Exposes the new DMR service features: status, streaming, vision,
# benchmark, request logs, warmup, keep-alive, speculative decoding.
# ===========================================================================


class DmrStatusResponse(BaseModel):
    """DMR health and status response."""

    online: bool
    url: str
    text_model: str
    vision_model: str
    embedding_model: str
    tiny_model: str
    chatbot_model: str = ""
    missing_models: list[str] = []
    vram: dict | None = None
    warmup_done: bool = False


@router.get("/dmr/status", response_model=DmrStatusResponse)
@limiter.limit("30/minute")
async def dmr_status(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Check DMR health, configured models, and GPU VRAM status."""
    from app.services import dmr

    online = await dmr._check_dmr_health()
    vram = await dmr._get_vram_info()
    missing: list[str] = []
    if online:
        try:
            validation = await dmr.validate_dmr_models()
            missing = validation.get("missing", [])
        except Exception:
            pass
    return DmrStatusResponse(
        online=online,
        url=settings.DMR_URL,
        text_model=settings.DMR_TEXT_MODEL,
        vision_model=settings.DMR_VISION_MODEL,
        embedding_model=settings.DMR_EMBEDDING_MODEL,
        tiny_model=settings.DMR_TINY_MODEL,
        chatbot_model=getattr(settings, "DMR_CHATBOT_MODEL", "") or settings.DMR_TEXT_MODEL,
        missing_models=missing,
        vram=vram,
        warmup_done=dmr.is_warmup_done(),
    )


class DmrChatRequest(BaseModel):
    """DMR chat request with streaming and tool calling support."""

    model_config = ConfigDict(populate_by_name=True)

    prompt: str
    model: str | None = None
    system: str | None = None
    max_tokens: int | None = 512
    temperature: float = 0.7
    stream: bool = False
    tools: list[dict] | None = None
    response_schema: dict | None = Field(default=None, alias="schema")


@router.post("/dmr/chat")
@limiter.limit("20/minute")
async def dmr_chat(
    request: Request,
    payload: DmrChatRequest,
    current_user: User = Depends(get_current_user),
):
    """Direct DMR chat with streaming, tool calling, and JSON mode support.

    When `stream=True`, returns a streaming response (SSE format).
    Otherwise returns the complete response as JSON.
    """
    from app.services.dmr import call_dmr_chat

    result = await call_dmr_chat(
        payload.prompt,
        schema=payload.response_schema,
        model_override=payload.model,
        max_tokens=payload.max_tokens,
        system=payload.system,
        tools=payload.tools,
        stream=payload.stream,
        temperature=payload.temperature,
    )

    if payload.stream and "stream" in result:
        from fastapi.responses import StreamingResponse

        async def generate():
            async for chunk in result["stream"]:
                yield f"data: {json.dumps({'content': chunk})}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(generate(), media_type="text/event-stream")

    return result


class DmrVisionRequest(BaseModel):
    """DMR vision (multimodal) request."""

    image_base64: str
    prompt: str
    max_tokens: int = 60
    model: str | None = None


class DmrVisionResponse(BaseModel):
    """DMR vision response."""

    text: str | None = None
    error: str | None = None


@router.post("/dmr/vision", response_model=DmrVisionResponse)
@limiter.limit("10/minute")
async def dmr_vision(
    request: Request,
    payload: DmrVisionRequest,
    current_user: User = Depends(get_current_user),
):
    """Send an image + text prompt to DMR's vision model (qwen3-vl)."""
    from app.services.dmr import call_dmr_vision

    # Ensure it's a data URI
    image_uri = payload.image_base64
    if not image_uri.startswith("data:"):
        image_uri = f"data:image/jpeg;base64,{image_uri}"

    text = await call_dmr_vision(
        image_uri,
        payload.prompt,
        max_tokens=payload.max_tokens,
        model_override=payload.model,
    )
    if text is None:
        return DmrVisionResponse(error="DMR vision failed — model may be offline or insufficient VRAM")
    return DmrVisionResponse(text=text)


class DmrBenchmarkRequest(BaseModel):
    """DMR benchmark request."""

    model: str
    force: bool = False


@router.post("/dmr/benchmark")
@limiter.limit("5/minute")
async def dmr_benchmark(
    request: Request,
    payload: DmrBenchmarkRequest,
    current_user: User = Depends(get_current_user),
):
    """Benchmark a DMR model's performance (tokens per second).  Cached for 1 hour."""
    from app.services.dmr import get_model_benchmark

    result = await get_model_benchmark(payload.model, force=payload.force)
    if result is None:
        raise HTTPException(status_code=502, detail="Benchmark failed — DMR may be offline")
    return result


@router.get("/dmr/requests")
@limiter.limit("10/minute")
async def dmr_requests(
    request: Request,
    model: str | None = None,
    limit: int = 50,
    current_user: User = Depends(get_current_user),
):
    """Fetch recent DMR request/response pairs for debugging."""
    from app.services.dmr import get_dmr_requests

    return await get_dmr_requests(model=model, limit=limit)


@router.post("/dmr/warmup")
@limiter.limit("2/minute")
async def dmr_warmup(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Trigger DMR model warm-up (pre-load models into VRAM)."""
    from app.services.dmr import is_warmup_done, reset_warmup, warmup_models

    # Reset the warmup flag so it runs again — force bypasses the
    # distributed lock since this is an explicit admin re-warm.
    reset_warmup()
    await warmup_models(force=True)
    return {"status": "warmup complete", "warmup_done": is_warmup_done()}


class DmrKeepAliveRequest(BaseModel):
    """DMR keep-alive configuration request."""

    model: str
    keep_alive: str = "5m"


@router.post("/dmr/keep-alive")
@limiter.limit("10/minute")
async def dmr_keep_alive(
    request: Request,
    payload: DmrKeepAliveRequest,
    current_user: User = Depends(get_current_user),
):
    """Configure keep-alive for a DMR model so it stays loaded in VRAM."""
    from app.services.dmr import configure_keep_alive

    await configure_keep_alive(payload.model, keep_alive=payload.keep_alive)
    return {"status": "configured", "model": payload.model, "keep_alive": payload.keep_alive}


class DmrSpeculativeDecodingRequest(BaseModel):
    """DMR speculative decoding configuration request."""

    model: str
    draft_model: str = "hf.co/Qwen/Qwen3-0.6B-GGUF"


@router.post("/dmr/speculative-decoding")
@limiter.limit("2/minute")
async def dmr_speculative_decoding(
    request: Request,
    payload: DmrSpeculativeDecodingRequest,
    current_user: User = Depends(get_current_user),
):
    """Configure speculative decoding: use a small draft model to speed up a larger one."""
    from app.services.dmr import configure_speculative_decoding

    await configure_speculative_decoding(payload.model, draft_model=payload.draft_model)
    return {
        "status": "configured",
        "model": payload.model,
        "draft_model": payload.draft_model,
    }


# ===========================================================================
# Emoji & Icon Generation
# Uses DMR for prompt enhancement + local-diffusers (SD 1.5) or Cloudflare
# FLUX for generation.  Produces small, vibrant images suitable for social
# media content — emojis, stickers, icons, badges, reaction faces, etc.
# ===========================================================================


class EmojiGenerateRequest(BaseModel):
    """Request for emoji/icon generation.

    The `concept` is a short description of what the emoji should depict
    (e.g. "happy cloud", "fire rocket", "thumbs up").  DMR enhances it into
    a full SD prompt with style modifiers.  The generated image is a small
    square (256x256 or 512x512) with transparent or solid background.
    """

    concept: str
    style: str = "flat"  # flat | 3d | kawaii | pixel | outline | gradient
    size: int = 512  # 256 | 512 | 768
    background: str = "transparent"  # transparent | white | colored
    bg_color: str | None = None  # hex color when background="colored"
    negative_prompt: str = ""
    seed: int = 0
    steps: int = 25
    cfg_scale: float = 8.0
    provider: str = "local-diffusers"  # local-diffusers | cloudflare
    enhance_prompt: bool = True  # use DMR to enhance the concept into a full SD prompt
    remove_bg: bool = True  # remove background post-generation (when background="transparent")


class EmojiGenerateResponse(BaseModel):
    """Response for emoji/icon generation."""

    image_base64: str
    format: str = "base64"
    concept: str
    enhanced_prompt: str
    style: str
    size: int
    provider: str
    quality_check: dict | None = None


# Style presets for emoji/icon generation
_EMOJI_STYLE_PRESETS: dict[str, dict] = {
    "flat": {
        "positive": "flat design, simple shapes, bold outlines, vibrant solid colors, minimalist, vector style, centered, clean",
        "negative": "3d, realistic, photographic, complex details, shadows, gradients, textures",
    },
    "3d": {
        "positive": "3d render, soft lighting, smooth surfaces, rounded shapes, cute, glossy, octane render, blender style, centered",
        "negative": "flat, 2d, sketch, rough, pixelated, low poly",
    },
    "kawaii": {
        "positive": "kawaii style, cute, adorable, big eyes, pastel colors, simple, japanese emoji, sticker style, centered, white outline",
        "negative": "scary, realistic, dark, complex, detailed background",
    },
    "pixel": {
        "positive": "pixel art, 8-bit, retro game style, sharp pixels, limited color palette, pixelated, centered",
        "negative": "smooth, realistic, 3d, gradient, high resolution detail",
    },
    "outline": {
        "positive": "line art, thick black outline, minimal fill, simple, clean, vector outline style, centered",
        "negative": "shading, gradient, 3d, realistic, photographic, texture",
    },
    "gradient": {
        "positive": "gradient colors, modern, glossy, vibrant, smooth, app icon style, centered, rounded",
        "negative": "flat, dull, pixelated, sketch, rough",
    },
}


def _build_emoji_prompt(concept: str, style: str, background: str, bg_color: str | None) -> tuple[str, str]:
    """Build a positive and negative prompt for emoji/icon generation.

    Returns (positive_prompt, negative_prompt).
    """
    preset = _EMOJI_STYLE_PRESETS.get(style, _EMOJI_STYLE_PRESETS["flat"])

    # Background handling
    bg_prompt = ""
    if background == "transparent":
        # SD 1.5 doesn't support transparency — generate on white/gray, remove in post
        bg_prompt = "on plain white background, isolated, no background details"
    elif background == "white":
        bg_prompt = "on plain white background, isolated"
    elif background == "colored" and bg_color:
        bg_prompt = f"on solid {bg_color} background, isolated"

    positive = f"{concept}, {preset['positive']}, {bg_prompt}, high quality, detailed"
    negative = preset["negative"]
    if background == "transparent":
        negative += ", complex background, scenery, landscape, multiple objects"

    return positive, negative


async def _remove_background_white(image_b64: str, tolerance: int = 30) -> str:
    """Remove near-white background from an image, making it transparent.

    Uses PIL to replace pixels close to white with transparency.
    Returns a PNG base64 string with alpha channel.
    """
    import base64
    import io

    from PIL import Image

    # Decode the base64 image
    img_data = base64.b64decode(image_b64)
    img = Image.open(io.BytesIO(img_data)).convert("RGBA")

    # Get pixel data
    pixels = img.load()
    if pixels is None:
        raise RuntimeError("Failed to load image pixel data")
    width, height = img.size

    for y in range(height):
        for x in range(width):
            r, g, b, a = pixels[x, y]
            # If pixel is near-white, make it transparent
            if r > 255 - tolerance and g > 255 - tolerance and b > 255 - tolerance:
                pixels[x, y] = (255, 255, 255, 0)

    # Save as PNG (supports alpha)
    output = io.BytesIO()
    img.save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode("utf-8")


@router.post("/emoji/generate", response_model=EmojiGenerateResponse)
@limiter.limit("10/minute")
async def generate_emoji(
    request: Request, payload: EmojiGenerateRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """Generate an emoji or icon for social media content.

    Pipeline:
    1. DMR enhances the concept into a full SD prompt (if enhance_prompt=True)
    2. Local Diffusers (SD 1.5) or Cloudflare FLUX generates the image
    3. Background is removed if background="transparent" (PIL white → alpha)
    4. Optional: DMR vision quality check

    The result is a small square image (256-768px) suitable for use as:
    - Custom emoji reactions
    - Story stickers
    - Post icons and badges
    - Profile badges
    - Content decorations
    """
    import time as _time

    from app.services.inference import (
        _call_local_diffusers_txt2img,
        _call_workers_ai_image,
        _get_provider_config,
    )

    # Check quota
    team = await db.get(Team, team_id)
    if team:
        await check_quota("ai_calls_per_month", team.id, db)

    # Step 1: Build the prompt
    concept = payload.concept.strip()
    if not concept:
        raise HTTPException(status_code=400, detail="concept is required")

    if payload.enhance_prompt:
        # Use DMR to enhance the concept into a rich emoji prompt
        from app.services.dmr import call_dmr_chat

        style_desc = {
            "flat": "flat vector design with bold outlines and solid colors",
            "3d": "3D render with soft lighting and rounded shapes",
            "kawaii": "kawaii Japanese cute style with big eyes",
            "pixel": "8-bit pixel art with limited color palette",
            "outline": "line art with thick black outlines",
            "gradient": "modern gradient style with glossy finish",
        }.get(payload.style, "flat design")

        enhance_prompt = f"""Enhance this emoji concept into a detailed image generation prompt.

Concept: "{concept}"
Style: {style_desc}

Return ONLY a single line prompt (no explanation, no markdown) that describes:
- The subject in detail (expression, pose, features)
- The art style
- Colors and lighting
- Background (plain, isolated)

Keep it under 100 words. Start directly with the subject description."""

        try:
            dmr_result = await call_dmr_chat(
                enhance_prompt,
                max_tokens=150,
                temperature=0.4,
            )
            enhanced_concept = dmr_result.get("text", "").strip()
            if enhanced_concept and len(enhanced_concept) > 10:
                concept = enhanced_concept
        except Exception as exc:
            logger.warning(f"[emoji] DMR prompt enhancement failed: {exc}")
            # Fall back to raw concept

    # Step 2: Build full SD prompt with style preset
    positive_prompt, style_negative = _build_emoji_prompt(concept, payload.style, payload.background, payload.bg_color)
    negative_prompt = f"{payload.negative_prompt}, {style_negative}".strip(", ")

    # Step 3: Generate the image
    start = _time.perf_counter()
    result = None
    provider_used = payload.provider

    if payload.provider == "local-diffusers":
        try:
            result = await _call_local_diffusers_txt2img(
                prompt=positive_prompt,
                negative_prompt=negative_prompt,
                width=payload.size,
                height=payload.size,
                steps=payload.steps,
                cfg_scale=payload.cfg_scale,
                seed=payload.seed,
            )
        except HTTPException as exc:
            logger.warning(f"[emoji] Local Diffusers failed ({exc.status_code}), trying Cloudflare")
            provider_used = "cloudflare"

    if result is None:
        # Fall back to Cloudflare FLUX schnell
        from app.services.cf_models import CF_TXT2IMG_FREE

        _, model, api_key = await _get_provider_config("cloudflare", team.id if team else None, db)
        model = CF_TXT2IMG_FREE  # FLUX schnell — best for simple icons
        try:
            result = await _call_workers_ai_image(
                prompt=positive_prompt,
                model=model,
                api_key=api_key,
                negative_prompt=negative_prompt,
                width=payload.size,
                height=payload.size,
                steps=min(payload.steps, 4),  # FLUX schnell max 8, default 4
                cfg_scale=payload.cfg_scale,
            )
            provider_used = "cloudflare"
        except HTTPException as exc:
            logger.warning(f"[emoji] Cloudflare also failed ({exc.status_code})")

    if result is None:
        raise HTTPException(
            status_code=502,
            detail="All image generation providers failed (local Diffusers + Cloudflare)",
        )

    image_b64 = result["image_base64"]
    gen_time = _time.perf_counter() - start

    # Step 4: Remove background if requested
    if payload.background == "transparent" and payload.remove_bg:
        try:
            image_b64 = await _remove_background_white(image_b64, tolerance=30)
        except Exception as exc:
            logger.warning(f"[emoji] Background removal failed: {exc}")

    # Step 5: Optional quality check via DMR vision
    quality_check = None
    try:
        from app.services.dmr import call_dmr_vision

        # Convert to data URI for vision model
        data_uri = f"data:image/png;base64,{image_b64}"
        vision_prompt = (
            "Rate this emoji/icon image quality from 1-10. "
            "Is it clear, recognizable, and suitable for social media? "
            'Return JSON: {"score": int, "clear": bool, "suitable": bool, "issues": str}'
        )
        vision_result = await call_dmr_vision(
            data_uri,
            vision_prompt,
            max_tokens=100,
        )
        if vision_result:
            from app.services.dmr import _parse_json_response

            quality_check = _parse_json_response(vision_result)
            if quality_check.get("_parse_error"):
                quality_check = {"raw_assessment": vision_result[:200]}
    except Exception as exc:
        logger.debug("[emoji] Vision quality check failed (%s)", type(exc).__name__)

    logger.info("[emoji] Generated image in %.1fs", gen_time)

    return EmojiGenerateResponse(
        image_base64=image_b64,
        concept=payload.concept,
        enhanced_prompt=positive_prompt,
        style=payload.style,
        size=payload.size,
        provider=provider_used,
        quality_check=quality_check,
    )


class EmojiBatchRequest(BaseModel):
    """Batch emoji generation — generate multiple emojis in one request."""

    concepts: list[str]
    style: str = "flat"
    size: int = 512
    background: str = "transparent"
    bg_color: str | None = None
    seed: int = 0
    steps: int = 25
    cfg_scale: float = 8.0
    provider: str = "local-diffusers"
    enhance_prompt: bool = True
    remove_bg: bool = True


class EmojiBatchResponse(BaseModel):
    """Response for batch emoji generation."""

    emojis: list[dict]  # list of {concept, image_base64, success, error?}


@router.post("/emoji/batch", response_model=EmojiBatchResponse)
@limiter.limit("5/minute")
async def generate_emoji_batch(
    request: Request, payload: EmojiBatchRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """Generate multiple emojis/icons in a single request.

    Useful for creating a full sticker pack or icon set.
    Limited to 10 concepts per request.
    """
    if len(payload.concepts) > 10:
        raise HTTPException(status_code=400, detail="Maximum 10 concepts per batch")
    if not payload.concepts:
        raise HTTPException(status_code=400, detail="At least one concept required")

    # Check quota
    team = await db.get(Team, team_id)
    if team:
        await check_quota("ai_calls_per_month", team.id, db)

    emojis = []
    for concept in payload.concepts:
        try:
            # Reuse the single emoji generation logic
            single_req = EmojiGenerateRequest(
                concept=concept,
                style=payload.style,
                size=payload.size,
                background=payload.background,
                bg_color=payload.bg_color,
                seed=payload.seed,
                steps=payload.steps,
                cfg_scale=payload.cfg_scale,
                provider=payload.provider,
                enhance_prompt=payload.enhance_prompt,
                remove_bg=payload.remove_bg,
            )
            # Call the internal logic directly (not the HTTP endpoint)
            result = await generate_emoji(request, single_req, team_id, current_user=current_user, db=db)
            emojis.append(
                {
                    "concept": concept,
                    "image_base64": result.image_base64,
                    "success": True,
                    "provider": result.provider,
                    "quality_check": result.quality_check,
                }
            )
        except Exception as exc:
            emojis.append(
                {
                    "concept": concept,
                    "success": False,
                    "error": str(exc)[:200],
                }
            )

    return EmojiBatchResponse(emojis=emojis)


@router.get("/emoji/styles")
@limiter.limit("30/minute")
async def list_emoji_styles(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """List available emoji/icon styles and their descriptions."""
    return {
        "styles": {
            name: {
                "description": preset["positive"][:100],
                "positive_modifiers": preset["positive"],
                "negative_modifiers": preset["negative"],
            }
            for name, preset in _EMOJI_STYLE_PRESETS.items()
        },
        "sizes": [256, 512, 768],
        "backgrounds": ["transparent", "white", "colored"],
        "providers": ["local-diffusers", "cloudflare"],
    }


class GenerateBlogArticleRequest(BaseModel):
    topic: str = Field(default="Weekly Cloud Computing Trends", max_length=200)
    slug: str | None = Field(
        default=None,
        max_length=120,
        description="Article slug — defaults to {YYYY-MM-DD}-{slugified topic}.",
    )
    publish: bool = True
    extra_context: str = Field(default="", max_length=2000)


class GenerateBlogArticleResponse(BaseModel):
    slug: str
    url: str
    title: str
    excerpt: str
    category: str
    read_time: str
    created: bool
    social_post: str


@router.post("/generate-blog-article", response_model=GenerateBlogArticleResponse)
@limiter.limit("10/minute")
async def generate_blog_article(
    request: Request, body: GenerateBlogArticleRequest, team_id: TeamId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """Generate a full blog article via DMR and publish it to the
    cloudless.gr datalake so it appears at https://cloudless.gr/blog.

    Idempotent per slug — re-running with the same slug returns the existing
    article instead of regenerating (default slug is date-prefixed, so
    same-day workflow retries don't duplicate or re-spend inference).
    """
    from app.services import blog_articles

    slug = blog_articles.slugify(body.slug or "") or blog_articles.default_slug(body.topic)

    existing = await blog_articles.get_published_article(slug)
    if existing:
        return GenerateBlogArticleResponse(
            slug=slug,
            url=f"https://cloudless.gr/blog/{slug}",
            title=existing.get("title", ""),
            excerpt=existing.get("excerpt", ""),
            category=existing.get("category", "Cloud"),
            read_time=existing.get("readTime", ""),
            created=False,
            social_post=(existing.get("socialPost") or "").strip(),
        )

    team = await db.get(Team, team_id)

    brand_context_str = ""
    if team:
        from app.services.brand_compliance import load_brand_context

        _, _, brand_context_str = await load_brand_context(db, team.id)

    prompt = blog_articles.build_article_prompt(body.topic, body.extra_context)
    try:
        result = await call_inference(
            prompt,
            provider_name="dmr",
            db=db,
            team_id=team.id if team else None,
            schema=blog_articles.ARTICLE_SCHEMA,
            max_tokens=3500,
            brand_context=brand_context_str or None,
            platform="blog",
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AI generation failed: {exc}") from exc

    generated = result if isinstance(result, dict) else None
    if generated and isinstance(generated.get("json"), dict):
        generated = generated["json"]
    if not isinstance(generated, dict) or not generated:
        # Some providers return raw text — try to parse JSON out of it.
        raw = result.get("text", "") if isinstance(result, dict) else ""
        match = re.search(r"\{.*\}", raw, re.S)
        try:
            generated = json.loads(match.group(0)) if match else None
        except json.JSONDecodeError:
            generated = None
    if not generated:
        raise HTTPException(status_code=502, detail="AI did not return a usable article")

    article = blog_articles.assemble_article(slug, generated, body.topic)

    if body.publish:
        await blog_articles.publish_article(article)

    # The canonical link travels via link_url — strip any URL the model
    # invented inside the social copy so it can't post a wrong link.
    social_post = blog_articles.clean_social_post(generated.get("socialPost") or "")

    return GenerateBlogArticleResponse(
        slug=slug,
        url=f"https://cloudless.gr/blog/{slug}",
        title=article["title"],
        excerpt=article["excerpt"],
        category=article["category"],
        read_time=article["readTime"],
        created=bool(body.publish),
        social_post=social_post,
    )
