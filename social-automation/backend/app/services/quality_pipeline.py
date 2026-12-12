"""Shared quality pipeline: NLP plain-English check + spellcheck + SEO scoring + auto-improvement.

Every content-generating endpoint should run ``apply_quality_pipeline`` to ensure
consistent quality across all workflows:

1. **Spellcheck** — ``auto_correct`` via LanguageTool (grammar + spelling).
2. **NLP** — ``run_nlp_check_and_fix`` to flag and rewrite jargon / hard sentences.
3. **SEO** — ``analyze_seo`` to score the content against platform best practices.
4. **Auto-improve** — if the SEO score is below the target (default 90), the
   pipeline regenerates the content with explicit recommendations fed back
   into the LLM prompt, then re-checks. Up to ``max_iterations`` rounds.

The helper is advisory — it never raises. If any step fails, the best available
version of the content is returned with a diagnostic report.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.cf_models import CF_TEXT_FREE
from app.services.spellcheck import auto_correct, detect_gibberish

logger = logging.getLogger(__name__)

T = TypeVar("T")
_BUDGET_EPSILON_S = 0.02


class _PipelineBudgetTimeout(Exception):
    """A pipeline step consumed the caller-provided wall-clock budget."""


def _deadline_from_budget(time_budget_s: float | None) -> float | None:
    """Translate an optional relative budget into a monotonic deadline."""
    if time_budget_s is None or time_budget_s <= 0:
        return None
    return time.monotonic() + time_budget_s


def _remaining_budget(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return max(0.0, deadline - time.monotonic())


async def _await_within_budget(
    factory: Callable[[], Awaitable[T]],
    *,
    step: str,
    deadline: float | None,
    result: QualityResult,
) -> T:
    """Await one advisory pipeline step inside the remaining wall-clock budget.

    A timeout is treated exactly like the pipeline's existing infrastructure
    exceptions: non-fatal, annotated, and the caller continues with the best
    content already available. The factory form avoids creating coroutines we
    intentionally do not start after the budget is exhausted.
    """
    remaining = _remaining_budget(deadline)
    if remaining is not None and remaining <= _BUDGET_EPSILON_S:
        result.budget_exhausted = True
        if step not in result.timeout_steps:
            result.timeout_steps.append(step)
        logger.warning("Quality pipeline budget exhausted before %s", step)
        raise _PipelineBudgetTimeout(step)

    try:
        if remaining is None:
            return await factory()
        return await asyncio.wait_for(factory(), timeout=remaining)
    except TimeoutError as exc:
        result.budget_exhausted = True
        if step not in result.timeout_steps:
            result.timeout_steps.append(step)
        logger.warning("Quality pipeline step %s timed out with the remaining gate budget", step)
        raise _PipelineBudgetTimeout(step) from exc


@dataclass
class QualityResult:
    """Result of the quality pipeline."""

    content: str
    hashtags: list[str]
    seo_score: dict[str, Any] = field(default_factory=dict)
    nlp_report: dict[str, Any] = field(default_factory=dict)
    sofia_score: int = 0
    spellcheck_applied: bool = False
    gibberish_tokens: list[str] = field(default_factory=list)
    iterations: int = 0
    improved: bool = False
    budget_exhausted: bool = False
    timeout_steps: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "content": self.content,
            "hashtags": self.hashtags,
            "seo_score": self.seo_score,
            "nlp_report": self.nlp_report,
            "sofia_score": self.sofia_score,
            "spellcheck_applied": self.spellcheck_applied,
            "gibberish_tokens": self.gibberish_tokens,
            "iterations": self.iterations,
            "improved": self.improved,
            "budget_exhausted": self.budget_exhausted,
            "timeout_steps": self.timeout_steps,
        }


async def apply_quality_pipeline(
    content: str,
    platform: str,
    hashtags: list[str] | None = None,
    *,
    db: AsyncSession | None = None,
    team_id: Any | None = None,
    provider_name: str = "dmr",
    model: str | None = None,
    target_score: int = 90,
    max_iterations: int = 2,
    run_nlp: bool = True,
    run_spellcheck: bool = True,
    run_seo: bool = True,
    topic: str = "",
    tone: str = "professional",
    time_budget_s: float | None = None,
    inference_timeout_s: float | None = None,
) -> QualityResult:
    """Apply the full quality pipeline to generated content.

    Parameters
    ----------
    content : str
        The generated post caption / body text.
    platform : str
        Target platform (linkedin, instagram, twitter, facebook, threads, tiktok).
    hashtags : list[str] | None
        Hashtags to include in SEO scoring and text assembly.
    db, team_id : optional
        Database session and team ID for inference calls (NLP fix + improve).
    provider_name, model : optional
        Inference provider and model for NLP fix and content improvement.
    target_score : int
        Minimum SEO overall score to accept (default 90).
    max_iterations : int
        Maximum number of improvement rounds (default 2).
    run_nlp, run_spellcheck, run_seo : bool
        Toggle individual quality steps.
    time_budget_s : float | None
        Optional wall-clock budget for the whole advisory pipeline. Steps that
        cannot fit are skipped/cancelled and the best available content is
        returned. ``None`` preserves the historical unbounded behavior.
    inference_timeout_s : float | None
        Optional per-provider inference budget used by NLP, SEO meta, and the
        improvement loop. ``None`` preserves provider defaults.

    Returns
    -------
    QualityResult
        The final content, hashtags, SEO score, NLP report, and metadata.
    """
    from app.services import seo as seo_service
    from app.services.plain_english import run_nlp_check_and_fix, sofia_nlp_score

    hashtags = hashtags or []
    result = QualityResult(content=content, hashtags=hashtags)
    effective_model = model or (CF_TEXT_FREE if provider_name == "cloudflare" else None)
    deadline = _deadline_from_budget(time_budget_s)

    # ── Step 1: Spellcheck ──────────────────────────────────────────────
    if run_spellcheck and content:
        try:
            corrected = await _await_within_budget(
                lambda: auto_correct(content),
                step="spellcheck",
                deadline=deadline,
                result=result,
            )
            if corrected and corrected.strip():
                result.content = corrected
                result.spellcheck_applied = True
        except _PipelineBudgetTimeout:
            pass
        except Exception as exc:
            logger.warning("Spellcheck failed (non-fatal): %s", exc)

    # ── Step 2: NLP plain-English check + fix ───────────────────────────
    if run_nlp and content:
        try:
            # run_nlp_check_and_fix expects slides + caption; we pass empty slides
            # and just the caption so it fixes the body text.
            _slides, fixed_caption, nlp_report = await _await_within_budget(
                lambda: run_nlp_check_and_fix(
                    slides=[],
                    caption=result.content,
                    provider_name=provider_name,
                    model=effective_model,
                    db=db,
                    team_id=team_id,
                    force_fix=True,
                    allow_fallback=True,
                    platform=platform,
                    inference_timeout_s=inference_timeout_s,
                ),
                step="nlp",
                deadline=deadline,
                result=result,
            )
            if fixed_caption and fixed_caption.strip():
                result.content = fixed_caption
            result.nlp_report = nlp_report.to_dict()
        except _PipelineBudgetTimeout:
            pass
        except Exception as exc:
            logger.warning("NLP check failed (non-fatal): %s", exc)

    # ── Step 3: SEO scoring + auto-improvement loop ─────────────────────
    # The gibberish guard runs inside the loop so regenerated copy is
    # re-checked: LLM mangling (``clientsget``, ``cloudless.g GGr``) passes
    # spellcheck/NLP untouched, so a residual flag forces one improvement
    # round even when the SEO score already meets the target.
    if not run_seo and result.content:
        try:
            result.gibberish_tokens = await _await_within_budget(
                lambda: detect_gibberish(result.content),
                step="gibberish",
                deadline=deadline,
                result=result,
            )
        except _PipelineBudgetTimeout:
            pass
        except Exception as exc:
            logger.warning("Gibberish check failed (non-fatal): %s", exc)

    if run_seo:
        for iteration in range(max_iterations + 1):
            if result.budget_exhausted:
                break
            result.iterations = iteration
            try:
                if result.content:
                    try:
                        result.gibberish_tokens = await _await_within_budget(
                            lambda: detect_gibberish(result.content),
                            step="gibberish",
                            deadline=deadline,
                            result=result,
                        )
                    except _PipelineBudgetTimeout:
                        raise
                    except Exception as exc:
                        logger.warning("Gibberish check failed (non-fatal): %s", exc)

                # Assemble text with hashtags for scoring
                full_text = result.content
                if result.hashtags:
                    tag_str = " ".join(f"#{h.lstrip('#')}" for h in result.hashtags)
                    full_text = f"{full_text}\n\n{tag_str}"

                seo_result = await _await_within_budget(
                    lambda: seo_service.analyze_seo(
                        text=full_text,
                        platform=platform,
                        db=db,
                        team_id=team_id,
                        provider_name=provider_name,
                        inference_timeout_s=inference_timeout_s,
                    ),
                    step="seo_analyze",
                    deadline=deadline,
                    result=result,
                )
                result.seo_score = seo_result.get("score", {})
                overall = result.seo_score.get("overall", 0)

                if (overall >= target_score and not result.gibberish_tokens) or iteration >= max_iterations:
                    break

                # ── Auto-improve: feed recommendations back to LLM ───────
                recs = result.seo_score.get("recommendations", [])
                rec_text = "\n".join(f"- {r}" for r in recs) if recs else "Improve length and hashtag coverage."
                if result.gibberish_tokens:
                    rec_text += "\n- Fix mangled/non-dictionary tokens (a dropped space or stray capital letter): " + ", ".join(result.gibberish_tokens)

                from app.services.inference import call_inference

                improve_prompt = f"""Improve this {platform} post to achieve a high SEO score (target: {target_score}+).

Current content:
"{result.content}"

Current hashtags: {result.hashtags}

SEO issues to fix:
{rec_text}

Current SEO score: {overall}/100

Requirements:
- Write at least 600 characters of natural, engaging content (minimum for LinkedIn SEO).
- Use plain everyday English (no jargon).
- Keep the same topic and meaning.
- Make it more detailed and valuable to the reader.
- Include a clear hook in the first line.
- End with a call to action.
- Include one relevant link for LinkedIn/Facebook (avoid links on Twitter/Threads/Instagram/TikTok).

Return JSON with: content (string), hashtags (array of strings without #)"""

                schema = {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string"},
                        "hashtags": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["content", "hashtags"],
                }

                improved = await _await_within_budget(
                    lambda: call_inference(
                        improve_prompt,
                        provider_name=provider_name,
                        db=db,
                        team_id=team_id,
                        schema=schema,
                        model_override=effective_model,
                        platform=platform,
                        timeout=inference_timeout_s,
                    ),
                    step="seo_improve",
                    deadline=deadline,
                    result=result,
                )

                new_content = improved.get("content", "").strip()
                new_hashtags = improved.get("hashtags", [])

                if new_content and len(new_content) > len(result.content):
                    # Spellcheck the improved content
                    if run_spellcheck:
                        try:
                            new_content = await _await_within_budget(
                                lambda: auto_correct(new_content),
                                step="improve_spellcheck",
                                deadline=deadline,
                                result=result,
                            )
                        except _PipelineBudgetTimeout:
                            raise
                        except Exception:
                            pass
                    result.content = new_content
                    result.improved = True

                if new_hashtags:
                    result.hashtags = [h.lstrip("#").strip() for h in new_hashtags if h.strip()]

            except _PipelineBudgetTimeout:
                break
            except Exception as exc:
                logger.warning("SEO scoring iteration %d failed (non-fatal): %s", iteration, exc)
                break

    # ── Final: Sofia copy-spec score on the finished text ────────────────
    if result.content:
        try:
            result.sofia_score, _issues = sofia_nlp_score(result.content)
        except Exception as exc:
            logger.warning("Sofia score failed (non-fatal): %s", exc)

    return result


# ── Publish-time gate ──────────────────────────────────────────────────────


@dataclass
class PublishGateResult:
    """Outcome of the go-live quality gate.

    ``passed=False`` means the content stayed below the minimum composite
    score after the improvement loop (or still carries gibberish tokens) —
    the caller must not publish it. ``content`` always holds the best
    available version (spellchecked/NLP-fixed/improved where possible).
    """

    passed: bool
    content: str
    overall: int = 0
    min_score: int = 0
    gibberish_tokens: list[str] = field(default_factory=list)
    improved: bool = False
    reason: str = ""
    report: dict[str, Any] = field(default_factory=dict)


async def apply_publish_gate(
    *,
    content: str,
    platform: str,
    hashtags: list[str] | None = None,
    db: AsyncSession | None = None,
    team_id: Any | None = None,
    provider_name: str = "dmr",
    min_score: int | None = None,
    max_iterations: int | None = None,
    time_budget_s: float | None = None,
    inference_timeout_s: float | None = None,
) -> PublishGateResult:
    """Enforce the go-live quality bar on post content.

    Runs the full pipeline (spellcheck → NLP fix → SEO score + auto-improve)
    then requires ``overall >= PUBLISH_MIN_SEO_SCORE`` with zero residual
    gibberish tokens. Advisory on infrastructure failure — if scoring itself
    fails the gate passes with the best-effort content rather than blocking
    a publish over an internal error. ``PUBLISH_MIN_SEO_SCORE=0`` disables.
    """
    from app.core.config import get_settings

    settings = get_settings()
    threshold = settings.PUBLISH_MIN_SEO_SCORE if min_score is None else min_score
    iterations = settings.PUBLISH_QUALITY_MAX_ITERATIONS if max_iterations is None else max_iterations
    if inference_timeout_s is None:
        configured_timeout = float(getattr(settings, "PUBLISH_GATE_INFERENCE_TIMEOUT_S", 25.0) or 0)
        inference_timeout_s = configured_timeout if configured_timeout > 0 else None

    if threshold <= 0 or not content or not content.strip():
        return PublishGateResult(
            passed=True,
            content=content,
            min_score=threshold,
            reason="disabled" if threshold <= 0 else "no_content",
        )

    try:
        quality = await apply_quality_pipeline(
            content=content,
            platform=platform,
            hashtags=hashtags or [],
            db=db,
            team_id=team_id,
            provider_name=provider_name,
            target_score=threshold,
            max_iterations=iterations,
            time_budget_s=time_budget_s,
            inference_timeout_s=inference_timeout_s,
        )
    except Exception as exc:  # never block a publish on internal failure
        logger.warning("Publish gate failed open (non-fatal): %s", exc)
        return PublishGateResult(
            passed=True,
            content=content,
            min_score=threshold,
            reason=f"gate_error:{exc!r}"[:200],
        )

    overall = int((quality.seo_score or {}).get("overall") or 0)
    score_missing = not quality.seo_score or "overall" not in quality.seo_score
    if score_missing and quality.budget_exhausted and not quality.gibberish_tokens:
        # A timed-out provider is infrastructure failure, not a quality pass.
        # Do not manufacture a score — ship the best-effort copy under the
        # same fail-open contract as the existing gate_error path.
        return PublishGateResult(
            passed=True,
            content=quality.content,
            overall=0,
            min_score=threshold,
            improved=quality.improved or quality.spellcheck_applied,
            reason="gate_infra_timeout",
            report=quality.to_dict(),
        )

    passed = overall >= threshold and not quality.gibberish_tokens
    reason = ""
    if not passed:
        parts = [f"seo_score {overall}/100 below minimum {threshold}"]
        if quality.gibberish_tokens:
            parts.append("mangled tokens: " + ", ".join(quality.gibberish_tokens[:5]))
        reason = "; ".join(parts)

    return PublishGateResult(
        passed=passed,
        content=quality.content,
        overall=overall,
        min_score=threshold,
        gibberish_tokens=quality.gibberish_tokens,
        improved=quality.improved or quality.spellcheck_applied,
        reason=reason,
        report=quality.to_dict(),
    )


# ── Decorator for automatic quality enforcement ────────────────────────────


def with_quality(
    *,
    content_field: str = "content",
    hashtags_field: str = "hashtags",
    platform_field: str = "platform",
    target_score: int = 90,
    max_iterations: int = 2,
):
    """Decorator that auto-applies the quality pipeline to endpoint responses.

    Extracts ``content``, ``hashtags``, and ``platform`` from the Pydantic
    response model, runs the full quality pipeline, and patches the response
    with corrected content + SEO score + NLP report.

    Usage::

        @router.post("/generate-content")
        @with_quality(target_score=90)
        async def generate_content(...):
            ...

    The endpoint must return a Pydantic model (or dict) with the fields
    named by ``content_field``, ``hashtags_field``, and ``platform_field``.
    If the platform is not in the response, it falls back to the request's
    ``platform`` field.

    For image-generation endpoints, apply this to the **caption/alt_text**
    field — the image bytes are never touched.
    """
    import functools

    def decorator(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            result = await fn(*args, **kwargs)

            # Extract content, hashtags, platform from the response
            if hasattr(result, "model_dump"):
                data = result.model_dump()
            elif isinstance(result, dict):
                data = result
            else:
                return result  # can't process — return as-is

            content = data.get(content_field, "")
            hashtags = data.get(hashtags_field, [])
            platform = data.get(platform_field, "")

            # If no platform in response, try to get it from the request
            if not platform:
                # Look for a request object in kwargs or args
                for arg in list(args) + list(kwargs.values()):
                    if hasattr(arg, "platform"):
                        platform = arg.platform
                        break
                if not platform:
                    platform = "linkedin"  # safe default

            if not content:
                return result  # nothing to quality-check

            # Find db and team_id from kwargs (FastAPI dependency injection)
            db = kwargs.get("db")
            team_id = None
            # Try to resolve team_id from db if available

            # Run the quality pipeline
            quality = await apply_quality_pipeline(
                content=content,
                platform=platform,
                hashtags=hashtags or [],
                db=db,
                team_id=team_id,
                target_score=target_score,
                max_iterations=max_iterations,
            )

            # Patch the response with quality results
            if hasattr(result, content_field):
                setattr(result, content_field, quality.content)
            elif isinstance(result, dict):
                result[content_field] = quality.content

            if hasattr(result, hashtags_field):
                setattr(result, hashtags_field, quality.hashtags)
            elif isinstance(result, dict):
                result[hashtags_field] = quality.hashtags

            # Add quality metadata if the model supports it
            for meta_field, meta_value in [
                ("seo_score", quality.seo_score or None),
                ("nlp_report", quality.nlp_report or None),
                ("quality", quality.to_dict() if quality.improved else None),
            ]:
                if meta_value is None:
                    continue
                if hasattr(result, meta_field):
                    setattr(result, meta_field, meta_value)
                elif isinstance(result, dict):
                    result[meta_field] = meta_value

            return result

        return wrapper

    return decorator
