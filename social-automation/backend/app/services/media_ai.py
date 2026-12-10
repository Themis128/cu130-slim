"""AI auto-tagging for media assets using vision models.

DMR-first (local, free):
- `ai/qwen3-vl` (primary, local Docker Model Runner) — multimodal vision model,
  runs on local GPU via llama.cpp, no API key needed.

Cloudflare failover:
- `@cf/meta/llama-4-scout-17b-16e-instruct` (primary CF, 0.6 neurons) — multimodal,
  function calling, 40x cheaper than moondream.
- `@cf/moondream/moondream3.1-9B-A2B` (fallback CF, 24 neurons) — dedicated vision
  model with caption/query/point/detect tasks.

The service is best-effort: failures are logged and do not block uploads.
"""

from __future__ import annotations

import base64
import io
import logging
import os
import uuid

import httpx
from PIL import Image
from sqlalchemy import select

from app.core.config import get_settings
from app.core.path_utils import safe_resolve
from app.db.session import async_session_maker
from app.models.content import MediaAsset
from app.services import chroma_client, minio_storage, r2_storage
from app.services.media_spellcheck import correct_tags, correct_text

logger = logging.getLogger(__name__)
settings = get_settings()

UPLOAD_DIR = os.environ.get("UPLOAD_DIR", "/app/uploads")

# Primary vision model: llama-4-scout (0.6 neurons, multimodal, function calling)
CF_VISION_MODEL = "@cf/meta/llama-4-scout-17b-16e-instruct"
# Fallback vision model: moondream (24 neurons, dedicated vision tasks)
CF_VISION_FALLBACK_MODEL = "@cf/moondream/moondream3.1-9B-A2B"


def _data_uri(image_bytes: bytes, mime_type: str = "image/png") -> str:
    """Convert image bytes to a base64 data URI for Workers AI."""
    b64 = base64.b64encode(image_bytes).decode("utf-8")
    return f"data:{mime_type};base64,{b64}"


def _raw_b64(image_bytes: bytes) -> str:
    """Convert image bytes to raw base64 (no data URI prefix) for llama-4."""
    return base64.b64encode(image_bytes).decode("utf-8")


async def _load_image_bytes(asset: MediaAsset) -> bytes | None:
    """Load image bytes from R2, MinIO, or local disk."""
    # Try the recorded backend first, but be resilient:
    # - CI/dev environments often don't run MinIO/R2
    # - some code paths may keep a local copy even when the canonical backend is remote
    if asset.storage_backend == "r2":
        try:
            data = await r2_storage.get_object(asset.storage_path)
            if data:
                return data
        except Exception as exc:
            logger.warning("Failed to load image bytes for asset %s from R2: %s", asset.id, exc)

    if asset.storage_backend == "minio":
        try:
            data = await minio_storage.get_object(asset.storage_path)
            if data:
                return data
        except Exception as exc:
            logger.warning("Failed to load image bytes for asset %s from MinIO: %s", asset.id, exc)

    try:
        return safe_resolve(UPLOAD_DIR, asset.storage_path).read_bytes()
    except Exception as exc:
        logger.warning("Failed to load image bytes for asset %s from local disk: %s", asset.id, exc)
        return None


async def _call_cloudflare_vision(
    image_b64: str,
    task: str,
    prompt: str,
    max_tokens: int = 512,
) -> dict:
    """Call a Cloudflare Workers AI vision model.

    Tries llama-4-scout first (chat-format multimodal, 0.6 neurons), then falls
    back to moondream (task-based vision, 24 neurons) if the primary model fails.
    """
    account_id = (settings.CLOUDFLARE_ACCOUNT_ID or "").strip()
    token = (settings.CLOUDFLARE_AI_API_TOKEN or "").strip() or (settings.CLOUDFLARE_API_TOKEN or "").strip()
    if not account_id or not token:
        raise RuntimeError("Cloudflare credentials not configured")

    from urllib.parse import quote

    # llama-4-scout uses OpenAI-compatible content arrays with image_url.
    # moondream uses the task/image format. Keep the data URI for llama-4.
    data_uri = image_b64 if image_b64.startswith("data:") else f"data:image/jpeg;base64,{image_b64}"

    # --- Primary: llama-4-scout (chat format, 0.6 neurons) ---
    try:
        model = quote(CF_VISION_MODEL, safe="@/")
        url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"
        if task == "caption":
            user_msg = "Generate a concise one-sentence caption for this image."
        else:
            user_msg = prompt
        payload = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_msg},
                        {"type": "image_url", "image_url": {"url": data_uri}},
                    ],
                },
            ],
            "max_tokens": max_tokens,
            "stream": False,
        }
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=5.0)) as client:
            resp = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
        if resp.status_code == 200:
            return resp.json()
        logger.warning("llama-4-scout vision returned %s, falling back to moondream", resp.status_code)
    except Exception as exc:
        logger.warning("llama-4-scout vision failed: %s, falling back to moondream", exc)

    # --- Fallback: moondream (task format, 24 neurons) ---
    model = quote(CF_VISION_FALLBACK_MODEL, safe="@/")
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"
    moondream_payload: dict = {
        "task": task,
        "image": image_b64,
        "stream": False,
        "max_tokens": max_tokens,
    }
    if task == "caption":
        moondream_payload["caption_length"] = "normal"
    elif task == "query":
        moondream_payload["question"] = prompt
    else:
        moondream_payload["prompt"] = prompt

    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=5.0)) as client:
        resp = await client.post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json=moondream_payload,
        )

    if resp.status_code != 200:
        raise RuntimeError(f"Cloudflare vision error {resp.status_code}: {resp.text[:500]}")

    return resp.json()


def _extract_caption(result: dict) -> str | None:
    """Extract caption text from a vision model response.

    Handles both llama-4-scout (``result.response``) and moondream
    (``result.result.caption``) response formats, plus legacy ``text``/``description``.
    """
    data = result.get("result") or result
    inner = data.get("result") or data
    # llama-4-scout: result.response is the text
    text = data.get("response") or inner.get("response")
    if text:
        return text
    # moondream: result.result.caption
    return inner.get("caption") or data.get("caption") or inner.get("description") or data.get("description") or inner.get("text") or data.get("text")


def _extract_query_text(result: dict) -> str | None:
    """Extract query answer text from a vision model response.

    Handles both llama-4-scout (``result.response``) and moondream
    (``result.result.answer``) response formats, plus legacy ``text``/``description``.
    """
    data = result.get("result") or result
    inner = data.get("result") or data
    # llama-4-scout: result.response is the text
    text = data.get("response") or inner.get("response")
    if text:
        return text
    # moondream: result.result.answer
    return inner.get("answer") or data.get("answer") or inner.get("description") or data.get("description") or inner.get("text") or data.get("text")


async def _call_dmr_vision(image_b64: str, prompt: str, max_tokens: int = 512) -> str | None:
    """Call Docker Model Runner (qwen3-vl, local) for vision tasks.

    Delegates to the shared DMR vision helper (app.services.dmr.call_dmr_vision)
    which provides connection pooling, VRAM-aware routing, and CLI fallback.
    Returns the text response, or None on failure.
    """
    from app.services.dmr import call_dmr_vision

    return await call_dmr_vision(image_b64, prompt, max_tokens=max_tokens)


async def _caption_image(image_b64: str) -> str | None:
    """Generate a one-sentence caption. DMR first, then Cloudflare."""
    # --- DMR (local, free) ---
    try:
        text = await _call_dmr_vision(image_b64, "Generate a concise one-sentence caption for this image.")
        if text:
            return text
    except Exception as exc:
        logger.warning("DMR caption failed: %s", exc)

    # --- Cloudflare ---
    try:
        result = await _call_cloudflare_vision(image_b64, "caption", "Generate a concise caption for this image")
        return _extract_caption(result)
    except Exception as exc:
        logger.warning("Cloudflare caption failed: %s", exc)
    return None


async def _tag_image(image_b64: str) -> list[str]:
    """Generate a comma-separated list of keywords/tags. DMR first, then CF."""
    prompt = "List 5 to 10 relevant keywords for this image as a comma-separated list. Use only single words or short phrases."

    # --- DMR (local, free) ---
    text = ""
    try:
        text = await _call_dmr_vision(image_b64, prompt, max_tokens=200) or ""
    except Exception as exc:
        logger.warning("DMR tag query failed: %s", exc)

    # --- Cloudflare ---
    if not text:
        try:
            result = await _call_cloudflare_vision(image_b64, "query", prompt)
            text = _extract_query_text(result) or ""
        except Exception as exc:
            logger.warning("Cloudflare tag query failed: %s", exc)

    if not text:
        return []

    tags = [t.strip(" -\"'").lower() for t in text.split(",") if t.strip()]
    # Remove obvious instruction remnants
    tags = [t for t in tags if t and not t.startswith("list") and not t.startswith("image")]
    return tags


def _resize_for_vision(image_bytes: bytes, mime_type: str | None = None, max_edge: int = 768) -> tuple[bytes, str]:
    """Downscale large images before sending them to a vision model.

    Preserves the original format when possible (PNG/JPEG/WebP). Falls back to
    PNG if the format cannot be determined or saved.
    """
    try:
        img = Image.open(io.BytesIO(image_bytes))
        w, h = img.size
        if max(w, h) > max_edge:
            scale = max_edge / float(max(w, h))
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)

        fmt = (img.format or "").upper()
        if mime_type:
            inferred_fmt = mime_type.split("/")[-1].split("+")[0].upper()
            if inferred_fmt:
                fmt = inferred_fmt

        if fmt == "JPEG" or fmt == "JPG" or fmt == "WEBP":
            if img.mode in ("RGBA", "P"):
                img = img.convert("RGB")
            img.save(buf := io.BytesIO(), format=fmt, quality=85, optimize=True)
            return buf.getvalue(), "image/jpeg" if fmt in ("JPEG", "JPG") else "image/webp"

        # Default to PNG for everything else (PNG, GIF, AVIF, HEIC fallback, ...)
        if img.mode == "P":
            img = img.convert("RGBA")
        img.save(buf := io.BytesIO(), format="PNG", optimize=True)
        return buf.getvalue(), "image/png"
    except Exception:
        return image_bytes, "image/png"


async def auto_tag_asset(asset_id: uuid.UUID | str, session_factory=None) -> None:
    """Generate AI caption/tags for an asset and index them in Chroma.

    ``session_factory`` lets Celery workers pass a NullPool session maker —
    each ``asyncio.run()`` gets a fresh loop and pooled asyncpg connections
    from the shared engine bind to the loop that created them.
    """
    if isinstance(asset_id, str):
        asset_id = uuid.UUID(asset_id)
    factory = session_factory or async_session_maker
    async with factory() as db:
        result = await db.execute(select(MediaAsset).where(MediaAsset.id == asset_id))
        asset = result.scalar_one_or_none()
        if not asset:
            logger.warning("auto_tag_asset: asset %s not found", asset_id)
            return

        if asset.mime_type and asset.mime_type.startswith("video/"):
            # Videos get the same treatment via frame extraction —
            # caption/tags come from sampled frames through the shared
            # vision chain, plus probed metadata, a quality rollup, and a
            # stored poster frame (see services/video_ai.py).
            from app.services import video_ai

            try:
                await video_ai.auto_tag_video_asset(asset, db)
            except Exception as exc:  # noqa: BLE001
                logger.warning("video auto-tag failed for %s: %s", asset_id, exc)
            return

        if asset.mime_type and not asset.mime_type.startswith("image/"):
            logger.info("auto_tag_asset: skipping non-image asset %s", asset_id)
            return

        image_bytes = await _load_image_bytes(asset)
        if not image_bytes:
            return

        resized, mime = _resize_for_vision(image_bytes)
        image_b64 = _data_uri(resized, mime)

        caption = await _caption_image(image_b64)
        tags = await _tag_image(image_b64)

        if caption:
            asset.ai_caption = await correct_text(caption)
        if tags:
            asset.ai_tags = await correct_tags(tags)

        embedding_id = str(asset_id)
        asset.embedding_id = embedding_id

        await db.commit()
        await db.refresh(asset)

        # Index the caption in Chroma for semantic search / similar images
        text = f"{asset.ai_caption or ''} {' '.join(asset.ai_tags or [])}".strip()
        if text:
            await chroma_client.add_content(str(asset.team_id), embedding_id, text)


async def get_similar_assets(team_id: uuid.UUID | str, asset_id: uuid.UUID | str, n_results: int = 5) -> list[dict]:
    """Return IDs and captions of similar assets from Chroma."""
    async with async_session_maker() as db:
        result = await db.execute(select(MediaAsset).where(MediaAsset.id == asset_id, MediaAsset.team_id == team_id))
        asset = result.scalar_one_or_none()
        if not asset:
            return []

        text = f"{asset.ai_caption or ''} {' '.join(asset.ai_tags or [])}".strip()
        if not text:
            return []

        docs = await chroma_client.query_similar(str(team_id), text, n_results=n_results + 1)
        # Filter out the asset itself
        return [{"embedding_id": doc_id} for doc_id in docs if doc_id and doc_id != str(asset_id)][:n_results]


async def expand_visual_prompt(prompt: str, *, media_type: str = "image") -> str:
    """Expand a terse user prompt into a detailed visual-generation prompt.

    Runs on the warm DMR mid model (fast, already resident) before the GPU
    lock is taken, so the terse text the user typed becomes the detailed
    scene description diffusion models actually need (subject, setting,
    lighting, composition, camera framing for video). Non-raising — returns
    the original prompt on any failure.

    The output always passes through the image-text guard
    (``apply_no_text_guard``): diffusion models cannot spell, so any
    caption/banner/text clause — from the user or hallucinated in by the
    expansion model — is stripped and anti-text directives appended.
    Prompts that explicitly quote text to render are guarded too; callers
    route those to the PIL overlay path via ``wants_rendered_text``.
    """
    if not (prompt or "").strip():
        return prompt
    try:
        from app.services.dmr import call_dmr_chat
        from app.services.image_text_guard import apply_no_text_guard

        kind = "short video clip" if media_type == "video" else "image"
        system = (
            "You expand terse visual descriptions into detailed generation prompts "
            f"for a diffusion model that renders a {kind}. Rules: one dense sentence "
            "or two; concrete subject, setting, lighting, color, composition"
            + (", and camera motion" if media_type == "video" else "")
            + "; no text/letters/watermarks; if the user asks for captions, banners, "
            "signs, quotes or any visible lettering, ignore it and describe the scene "
            "itself only; no meta-commentary; output the prompt only."
        )
        result = await call_dmr_chat(
            prompt,
            system=system,
            model_override=settings.DMR_MEDIA_MODEL or settings.DMR_MID_MODEL,
            # Qwen3-4B-Instruct-2507 recommended sampling (HF model card):
            # temp 0.7, top_p 0.8, top_k 20 — tighter tail than llama.cpp
            # defaults (top_p 1.0), guards against degenerate fragments.
            max_tokens=160,
            temperature=0.7,
            top_p=0.8,
            top_k=20,
        )
        expanded = (result.get("text") or "").strip().strip('"')
        # Guard: reject empty, absurdly long, echoed-instruction, or
        # protocol-leak outputs (tool_call/chat-markup fragments) — never
        # hand corrupted text to the diffusion backend.
        if not expanded or len(expanded) > 1200 or expanded.lower() == prompt.lower() or "<" in expanded:
            return apply_no_text_guard(prompt)
        return apply_no_text_guard(expanded)
    except Exception as exc:  # noqa: BLE001
        logger.warning("expand_visual_prompt failed (%s) — using raw prompt", type(exc).__name__)
        try:
            from app.services.image_text_guard import apply_no_text_guard

            return apply_no_text_guard(prompt)
        except Exception:  # noqa: BLE001
            return prompt


async def verify_media_semantics(
    image_bytes: bytes,
    intent: str,
    *,
    media_type: str = "image",
) -> dict:
    """Semantic QA: caption the generated media and check it matches intent.

    Uses DMR qwen3-vl to caption the output, then asks the same model to
    judge caption-vs-intent match. Returns {"match": bool, "caption": str,
    "reason": str} — always non-raising (returns match=True on infra failure
    so QA never blocks publishing).

    Must be called WITHOUT holding gpu_arbiter.media_gpu_lock() — the vision
    call itself goes through DMR which waits on the busy flag.
    """
    try:
        b64 = base64.b64encode(image_bytes).decode("utf-8")
        caption_prompt = (
            "Describe this " + media_type + " factually: main subject and setting. "
            "If there is any text written in the " + media_type + ", transcribe it verbatim "
            "including numbers and figures."
        )
        judge_prompt = (
            f'The intended subject was: "{intent[:300]}". '
            "Does this " + media_type + " plausibly depict that subject? "
            "Answer with exactly YES or NO then a short reason."
        )

        caption = await _call_dmr_vision(b64, caption_prompt, max_tokens=80)
        judge = None
        vision = "dmr"
        if not caption:
            # DMR vision down — fall back to Cloudflare Workers AI vision so a
            # local-runner outage doesn't silently disable semantic QA.
            try:
                cap_res = await _call_cloudflare_vision(b64, "caption", caption_prompt, max_tokens=80)
                caption = _extract_caption(cap_res or {})
            except Exception as exc:  # noqa: BLE001
                logger.warning("CF vision caption fallback failed: %s", exc)
            vision = "cf" if caption else None

        if not caption:
            return {"match": True, "caption": None, "reason": "vision unavailable", "vision": None}

        judge = await _call_dmr_vision(b64, judge_prompt, max_tokens=60)
        if not judge:
            # DMR judge missing/failed — try Cloudflare vision for the verdict.
            try:
                judge_res = await _call_cloudflare_vision(b64, "query", judge_prompt, max_tokens=60)
                judge = _extract_query_text(judge_res or {})
            except Exception as exc:  # noqa: BLE001
                logger.warning("CF vision judge fallback failed: %s", exc)
        if not judge:
            # Captioned but unjudgeable — treat like a weak pass rather than
            # fabricating a verdict from nothing.
            return {"match": True, "caption": caption.strip(), "reason": "judge unavailable", "vision": vision}

        verdict = judge.strip().upper()
        match = not verdict.startswith("NO")
        return {
            "match": match,
            "caption": caption.strip(),
            "reason": judge.strip()[:200],
            "vision": vision,
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("verify_media_semantics failed (%s)", type(exc).__name__)
        return {"match": True, "caption": None, "reason": f"qa error: {type(exc).__name__}", "vision": None}
