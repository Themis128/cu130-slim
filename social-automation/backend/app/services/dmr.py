"""Unified Docker Model Runner (DMR) client.

Consolidates all DMR interactions across the backend into a single module with:
  1. CLI fallback when HTTP API is unreachable (WSL2/Docker Desktop)
  2. Pre-flight health check with caching (skip DMR fast when offline)
  3. Connection pooling (shared httpx.AsyncClient with keep-alive)
  4. Retry on cold-start timeout (1 retry with backoff)
  5. Model warm-up on startup (pre-load models into VRAM)
  6. Per-request model routing (short→smollm3, complex→qwen3)
  7. Streaming support for long generations
  8. Shared vision helper (replaces duplicates in image_enhance.py & media_ai.py)
  9. Tool calling support (OpenAI function-calling format)
 10. Runtime configuration (POST /engines/_configure, re-applied per request,
     admin keep-alive/speculative overrides persisted and merged in)
 11. VRAM-aware routing (nvidia-smi, ComfyUI /system_stats fallback)
 12. Speculative decoding configuration (draft model for faster generation)
 13. Benchmark caching (cache TPS results for model selection)
 14. Request logging via DMR requests API

All public functions are async and safe to call concurrently.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import time
import uuid
from typing import Any

import httpx

from app.core.config import get_settings
from app.core.log_sanitize import sanitize_log_text

logger = logging.getLogger(__name__)
settings = get_settings()


class _Mutable:
    """Tiny namespace so module caches avoid CodeQL unused-global findings."""

    __slots__ = (
        "online",
        "last_check",
        "vram",
        "vram_check",
        "warmup_done",
        "warmup_lock_token",
        "configured",
        "overrides",
        "override_store_down_until",
        "client",
        "client_lock",
        "client_loop",
        "sem",
        "sem_loop",
    )

    def __init__(self) -> None:
        self.online: bool | None = None
        self.last_check: float = 0.0
        self.vram: dict[str, Any] = {}
        self.vram_check: float = 0.0
        self.warmup_done: bool = False
        self.warmup_lock_token: str | None = None
        self.configured: dict[str, float] = {}
        # Admin runtime overrides (keep_alive, speculative) per model —
        # local mirror of the Redis hash so they survive Redis outages.
        self.overrides: dict[str, dict[str, Any]] = {}
        self.override_store_down_until: float = 0.0
        self.client: httpx.AsyncClient | None = None
        self.client_lock = asyncio.Lock()
        self.client_loop: asyncio.AbstractEventLoop | None = None
        self.sem: asyncio.Semaphore | None = None
        self.sem_loop: asyncio.AbstractEventLoop | None = None


_state = _Mutable()


# ── Connection pool (improvement #3) ─────────────────────────────────────────
# Shared httpx.AsyncClient with keep-alive.  Created lazily on first use.
# The client AND its pooled connections are bound to the event loop that
# created them.  Celery prefork tasks run each invocation in a fresh
# ``asyncio.run()`` loop, so the client must be recreated when the running
# loop changes — otherwise a pooled socket from a dead loop fails instantly
# and the next call succeeds on a fresh socket (alternating health results).
async def _get_client() -> httpx.AsyncClient:
    """Return the shared httpx.AsyncClient, creating it if needed."""
    loop = asyncio.get_running_loop()
    if _state.client is not None and not _state.client.is_closed and _state.client_loop is loop:
        return _state.client
    # The lock binds to the first loop that contends for it — recreate it
    # alongside the client so cross-loop use can't deadlock/raise.
    if _state.client_loop is not loop:
        _state.client_lock = asyncio.Lock()
    async with _state.client_lock:
        loop = asyncio.get_running_loop()
        if _state.client is None or _state.client.is_closed or _state.client_loop is not loop:
            old = _state.client
            _state.client = httpx.AsyncClient(
                timeout=httpx.Timeout(300.0, connect=5.0),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
                headers={"Content-Type": "application/json"},
            )
            _state.client_loop = loop
            if old is not None and not old.is_closed:
                try:
                    await old.aclose()
                except Exception:
                    pass  # bound to a dead loop — abandon it
    return _state.client


async def close_client() -> None:
    """Close the shared HTTP client (call on app shutdown)."""
    if _state.client is not None:
        try:
            await _state.client.aclose()
        except Exception:
            pass
        _state.client = None
        _state.client_loop = None


# ── Health check with caching (improvement #2) ───────────────────────────────
_HEALTH_CACHE_TTL = 10.0  # seconds — avoid hammering the health endpoint


async def _check_dmr_health() -> bool:
    """Quick pre-flight check: is DMR reachable?  Cached for 10 seconds."""
    now = time.monotonic()
    if _state.online is not None and (now - _state.last_check) < _HEALTH_CACHE_TTL:
        return _state.online

    url = _dmr_base_url()
    # If DMR_URL is empty, DMR is disabled
    if not settings.DMR_URL:
        _state.online = False
        _state.last_check = now
        return False

    try:
        client = await _get_client()
        resp = await client.get(
            f"{url}/engines/v1/models",
            timeout=httpx.Timeout(2.0, connect=1.0),  # fast fail
        )
        _state.online = resp.status_code == 200
    except Exception:
        _state.online = False
    _state.last_check = now
    return bool(_state.online)


def _invalidate_health_cache() -> None:
    """Force the next health check to re-probe (call after a failure)."""
    _state.last_check = 0.0


def _dmr_base_url() -> str:
    """Base URL of the DMR runner (no /engines/... suffix)."""
    base = getattr(settings, "DMR_BASE_URL", "") or ""
    if base:
        return base.rstrip("/")
    return settings.DMR_URL.replace("/engines/llama.cpp/v1", "").rstrip("/")


# ── Concurrency guard (VRAM protection on the 8GB card) ──────────────────────
def _get_semaphore() -> asyncio.Semaphore:
    """Lazy semaphore — recreated when the running loop changes (celery tasks
    each run in a fresh asyncio.run loop; a semaphore bound to a dead loop
    raises "bound to a different event loop" on contention)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if _state.sem is None or _state.sem_loop is not loop:
        _state.sem = asyncio.Semaphore(max(1, getattr(settings, "DMR_MAX_CONCURRENCY", 4)))
        _state.sem_loop = loop
    return _state.sem


# ── Thinking-model output cleanup ────────────────────────────────────────────
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)

# Runner failed to start — typically CUDA OOM while another DMR model or
# ComfyUI holds VRAM. Triggers the GPU-heal retry path in chat calls.
_RUNNER_LOAD_RE = re.compile(
    r"unable to load runner|not enough GPU memory|terminated unexpectedly|failed to fit params",
    re.IGNORECASE,
)


def _strip_think_tags(text: str) -> str:
    """Remove <think>...</think> reasoning blocks (Qwen3 et al.) from output."""
    if "<think>" not in text:
        return text.strip()
    return _THINK_RE.sub("", text).strip()


async def validate_dmr_models() -> dict[str, Any]:
    """Check which configured/expected models are present in the runner store.

    Non-blocking diagnostic — used by health monitoring and admin status.
    Returns {"online": bool, "expected": [...], "present": [...], "missing": [...]}.
    """
    expected = {
        settings.DMR_TEXT_MODEL,
        settings.DMR_TINY_MODEL,
        getattr(settings, "DMR_MID_MODEL", ""),
        getattr(settings, "DMR_CHATBOT_MODEL", ""),
        settings.DMR_EMBEDDING_MODEL,
        settings.DMR_VISION_MODEL,
        "ai/qwen3:8b-q4_K_M",  # schema/JSON model
    }
    expected.discard("")
    if not settings.DMR_URL:
        return {"online": False, "expected": sorted(expected), "present": [], "missing": sorted(expected)}
    try:
        client = await _get_client()
        resp = await client.get(
            f"{_dmr_base_url()}/engines/v1/models",
            timeout=httpx.Timeout(5.0, connect=2.0),
        )
        if resp.status_code != 200:
            return {"online": False, "expected": sorted(expected), "present": [], "missing": sorted(expected)}
        data = resp.json()
        present_ids = {m.get("id", "") for m in data.get("data", [])}

        # Runner reports full refs like "docker.io/ai/llama3.2:latest" and
        # lowercases hf.co → huggingface.co — normalize before suffix-matching.
        def _norm(ref: str) -> str:
            return ref.lower().replace("hf.co/", "huggingface.co/")

        norm_ids = {_norm(p) for p in present_ids}
        present = {e for e in expected if any(p.endswith(_norm(e).split("ai/")[-1]) or _norm(e) in p for p in norm_ids)}
        missing = expected - present
        return {
            "online": True,
            "expected": sorted(expected),
            "present": sorted(present),
            "missing": sorted(missing),
            "available_models": sorted(present_ids),
        }
    except Exception as exc:
        logger.warning("DMR model validation failed: %s", exc)
        return {"online": False, "expected": sorted(expected), "present": [], "missing": sorted(expected), "error": str(exc)}


# ── CLI fallback (improvement #1) ─────────────────────────────────────────────


def _dmr_cli_run(model: str, prompt: str, timeout: int = 120) -> str | None:
    """Fall back to `docker model run` when the HTTP API is unreachable.

    Returns the model's text response, or None on failure.
    """
    try:
        result = subprocess.run(
            ["docker", "model", "run", model, prompt],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode == 0:
            return result.stdout.strip()
        logger.warning("DMR CLI fallback failed (rc=%s)", result.returncode)
    except subprocess.TimeoutExpired:
        logger.warning("DMR CLI fallback timed out (%ss)", timeout)
    except FileNotFoundError:
        logger.warning("docker CLI not found — DMR CLI fallback unavailable")
    except Exception as exc:
        logger.warning("DMR CLI fallback error (%s)", type(exc).__name__)
    return None


# ── VRAM-aware routing (improvement #11) ──────────────────────────────────────
_VRAM_CACHE_TTL = 5.0  # seconds


def _nvidia_smi_vram() -> dict[str, int] | None:
    """VRAM {used, free, total} MiB via nvidia-smi, or None when unavailable."""
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.free,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if result.returncode == 0:
            parts = result.stdout.strip().split(", ")
            if len(parts) >= 3:
                return {"used": int(parts[0]), "free": int(parts[1]), "total": int(parts[2])}
    except Exception:
        pass
    return None


async def _comfyui_vram() -> dict[str, int] | None:
    """VRAM {used, free, total} MiB via ComfyUI /system_stats.

    The API container has no nvidia-smi, so without this fallback the VRAM
    gate silently allows every load. ComfyUI shares the GPU and reports real
    device memory — good enough for conservative go/no-go decisions.
    """
    base = getattr(settings, "COMFYUI_URL", "")
    if not base:
        return None
    try:
        client = await _get_client()
        resp = await client.get(
            f"{base.rstrip('/')}/system_stats",
            timeout=httpx.Timeout(2.0, connect=1.0),
        )
        if resp.status_code != 200:
            return None
        cuda = [d for d in resp.json().get("devices") or [] if d.get("type") == "cuda"]
        if not cuda:
            return None
        mib = 1024 * 1024
        free = min(int(d.get("vram_free", 0)) for d in cuda) // mib
        total = min(int(d.get("vram_total", 0)) for d in cuda) // mib
        if not total:
            return None
        return {"used": max(total - free, 0), "free": free, "total": total}
    except Exception:
        return None


async def _get_vram_info() -> dict[str, int] | None:
    """Get GPU VRAM info ({used, free, total} MiB) or None when unmeasurable."""
    now = time.monotonic()
    if _state.vram and (now - _state.vram_check) < _VRAM_CACHE_TTL:
        return _state.vram

    vram = await asyncio.to_thread(_nvidia_smi_vram)
    if vram is None:
        vram = await _comfyui_vram()
    if vram:
        _state.vram = vram
        _state.vram_check = now
        return vram
    _state.vram = {}
    _state.vram_check = now
    return None


def _model_vram_mb(model: str) -> int:
    """Conservative VRAM estimate (MiB) for a model, by size in its name."""
    m = model.lower()
    if "smollm2" in m:
        return 512  # 360M model
    if "smollm3" in m:
        return 2048  # 3.1B model ~1.9GB
    if "0.6b" in m:
        return 768  # Qwen3-Embedding-0.6B ~0.6GB Q8
    if "embedding" in m:
        return 4096  # ai/qwen3-embedding is an 8B (~4.7GB Q4_K_M), not a small embedder
    if "vl" in m or "vision" in m:
        return 4096  # vision models ~5GB
    if "8b" in m or "7b" in m:
        return 4096  # 7-8B Q4 ~5GB
    if "4b" in m:
        return 3072  # 4B Q4_K_M ~2.7GB incl. KV
    if "3.2" in m or "3b" in m:
        return 2048  # 3B Q4 ~2GB
    return 2048  # default conservative


async def _queued_load_vram(model: str) -> int:
    """VRAM (MiB) already reserved by queued 'Loading...' loads, excluding `model`.

    WSL2/Docker-Desktop quirk: nvidia-smi and ComfyUI /system_stats
    under-report VRAM held by other containers, and queued DMR loads hold
    scheduler capacity without showing as 'used'. /api/ps marks queued
    loads with an epoch-0 expires_at ('Loading...' in `docker model ps`);
    a queued load that can never fit wedges every request behind it until
    client timeout — counting it as occupied forces the heal path first.

    Returns -1 when `model` itself is already resident (real expires_at):
    no load is needed at all, so VRAM pressure is irrelevant — without this
    the gate would heal-evict our own warm model under a foreign load storm.
    """
    try:
        client = await _get_client()
        resp = await client.get(f"{_dmr_base_url()}/api/ps", timeout=3.0)
        if resp.status_code != 200:
            return 0
    except Exception:
        return 0
    target = model.lower().replace("hf.co/", "huggingface.co/")
    reserved = 0
    for m in resp.json().get("models") or []:
        name = str(m.get("name", "")).lower()
        is_target = target in name or name in target
        if not str(m.get("expires_at", "")).startswith("0001-01-01"):
            if is_target:
                return -1  # target already resident — no load needed
            continue
        if is_target:
            continue
        reserved += _model_vram_mb(name)
    return reserved


async def _has_vram_for_model(model: str) -> bool:
    """Check if there's enough VRAM for the given model.  Conservative estimates."""
    if _model_is_cpu_pinned(model):
        return True  # CPU-pinned models don't need VRAM — never gate/heal
    queued = await _queued_load_vram(model)
    if queued < 0:
        return True  # already resident — no load needed regardless of pressure
    vram = await _get_vram_info()
    if not vram:
        return True  # can't check — allow it
    free_mb = vram.get("free", 0) - queued
    return free_mb >= _model_vram_mb(model)


async def _wait_for_queue_drain(model: str, max_wait: float = 45.0) -> bool:
    """Wait for queued 'Loading...' loads (other than `model`) to resolve.

    DMR holds inference requests until resources free — by design it never
    503s (docker/model-runner design doc), and /engines/unload only evicts
    *running* runners: queued load entries die only when their spawn
    completes or the owning client's timeout cancels them (loader.go).
    Joining a wedged queue just adds another immortal waiter, so we wait
    briefly for the storm to pass instead.  Returns True when no foreign
    queued load remains.
    """
    waited = 0.0
    while waited < max_wait:
        if await _queued_load_vram(model) <= 0:
            return True
        await asyncio.sleep(3.0)
        waited += 3.0
    return False


async def _unload_idle_models() -> None:
    """Unload all running models to free VRAM (best effort).

    POST /engines/unload is the runner's native endpoint (verified live
    2026-10-05 on Docker Desktop's bundled runner: returns 200
    {"unloaded_runners": N}). The listener can drop the connection while
    tearing runners down, so a transport error is followed by an /api/ps
    verification rather than treated as failure.

    Do NOT use the Ollama /api/chat keep_alive=0 trick: for a model that
    is still loading it queues a *new* load to serve the request before
    evicting — the 2026-10-05 unload-storm that wedged the scheduler.
    """
    url = _dmr_base_url()
    try:
        client = await _get_client()
    except Exception as exc:
        logger.debug("DMR unload skipped (%s)", type(exc).__name__)
        return
    try:
        resp = await client.post(f"{url}/engines/unload", json={"all": True}, timeout=30.0)
        if resp.status_code == 200:
            logger.info("DMR: unloaded runners via /engines/unload")
            return
        logger.debug("DMR /engines/unload -> %s", resp.status_code)
    except (httpx.TransportError, httpx.TimeoutException) as exc:
        # Listener may drop mid-teardown — verify instead of retrying.
        logger.debug("DMR unload transport blip (%s) — verifying", type(exc).__name__)
    except Exception as exc:
        logger.debug("DMR unload failed (%s)", type(exc).__name__)
        return
    try:
        await asyncio.sleep(2)
        ps = await client.get(f"{url}/api/ps", timeout=5.0)
        if ps.status_code == 200 and not ps.json().get("models"):
            logger.info("DMR: runners unloaded (verified via /api/ps)")
        else:
            logger.debug("DMR unload unverified — /api/ps still lists models")
    except Exception as exc:
        logger.debug("DMR post-unload verify failed (%s)", type(exc).__name__)


async def _free_gpu_memory() -> None:
    """Best-effort VRAM release before retrying a failed model load.

    Two sources of pressure on the shared 8GB card:
    - Other DMR runners still resident (DMR does not auto-unload;
      docker/model-runner#1014) — evicted via _unload_idle_models.
    - ComfyUI's cached checkpoints — released via POST /free, but only when
      its queue is idle so we don't kill an in-flight render.
    """
    await _unload_idle_models()
    base = getattr(settings, "COMFYUI_URL", "")
    if not base:
        return
    try:
        client = await _get_client()
        q = await client.get(f"{base.rstrip('/')}/queue", timeout=3.0)
        queue = q.json() if q.status_code == 200 else {}
        busy = len(queue.get("queue_running") or []) > 0
        if busy:
            logger.info("DMR OOM heal: ComfyUI busy — skipping /free")
            return
        await client.post(
            f"{base.rstrip('/')}/free",
            json={"unload_models": True, "free_memory": True},
            timeout=10.0,
        )
        logger.info("DMR OOM heal: freed ComfyUI model caches")
    except Exception as exc:
        logger.debug("DMR OOM heal: ComfyUI /free failed (%s)", type(exc).__name__)


# ── Per-request model routing (improvement #6) ────────────────────────────────

# Platform-aware routing tuned for the RTX 3070 8GB card.
#
# Two content tiers:
#   long-form  → DMR_TEXT_MODEL  (qwen3:8b, thinking model — best for professional
#                long copy, LinkedIn/Facebook posts, structured JSON)
#   short-form → DMR_MID_MODEL   (qwen3-4b-instruct-2507, non-thinking — fast,
#                punchy copy for Instagram/TikTok/X/Threads/YouTube; also the
#                chatbot model, kept warm via keep-alive 30m)
# Sub-200-char prompts on any platform still take the tiny model (smollm3),
# and schema requests always take the 8B regardless of platform.
LONG_FORM_PLATFORMS = frozenset({"linkedin", "facebook", "blog", "article"})
SHORT_FORM_PLATFORMS = frozenset(
    {
        "instagram",
        "tiktok",
        "twitter",
        "x",
        "threads",
        "youtube",
        "pinterest",
    }
)


def _select_model_by_complexity(
    prompt: str,
    schema: dict | None = None,
    model_override: str | None = None,
    platform: str | None = None,
) -> str:
    """Route to the appropriate model based on platform, task, and complexity.

    - Explicit model_override wins *only if it can serve a text task* —
      a mismatched override (embedder, vision) is coerced to the routed model
      so the correct model family is always chosen.
    - Long-form platforms (linkedin, facebook) → DMR_TEXT_MODEL.
    - Short-form platforms (instagram, tiktok, x, threads, youtube) →
      DMR_MID_MODEL (non-thinking instruct — much faster than the 8B thinking
      model and already warm for chatbots). Schema requests on these platforms
      also route here: json_object mode constrains decode to valid JSON, so
      the 4B can't malform the flat caption/hashtag schemas they use.
    - JSON/schema with no platform hint → DMR_TEXT_MODEL (complex nested
      schemas like carousel outlines get the most capable local model).
    - Short prompts (<200 chars, no platform hint) → DMR_TINY_MODEL.
    - Everything else → DMR_TEXT_MODEL.
    """
    p = platform.strip().lower() if platform else ""
    if p in SHORT_FORM_PLATFORMS:
        routed = settings.DMR_MID_MODEL
    elif schema or p in LONG_FORM_PLATFORMS:
        routed = settings.DMR_TEXT_MODEL
    elif len(prompt) < 200:
        routed = settings.DMR_TINY_MODEL
    else:
        routed = settings.DMR_TEXT_MODEL

    return _coerce_model_for_task(model_override, "text", routed)


# ── Task-family enforcement ─────────────────────────────────────────────────
# Every typed entry point coerces a model_override that cannot serve the call's
# modality: an embedding model cannot chat, a text-only model cannot see images.
# Without this, a stale/hardcoded override reaches llama.cpp and fails late (or
# worse, silently drops the image). Coerce-and-warn keeps the request working
# on the right model instead of erroring out.


def _model_task_family(model: str) -> str:
    """Classify a model ref by the task family it can serve."""
    m = model.lower()
    if "embed" in m:
        return "embedding"
    # Delimited "vl" (qwen3-vl) — a bare substring check would match "vllm"
    if re.search(r"(?:^|[-/_.:])vl(?:$|[-/_.:])|vision|multimodal", m):
        return "vision"
    return "text"


def _coerce_model_for_task(
    model: str | None,
    task: str,
    fallback: str,
) -> str:
    """Return ``model`` if it serves ``task``, else ``fallback`` with a warning."""
    if not model:
        return fallback
    family = _model_task_family(model)
    if family == task:
        return model
    logger.warning(
        "DMR model %r cannot serve %s requests (family=%s) — using %s",
        sanitize_log_text(model, 120),
        sanitize_log_text(task, 60),
        sanitize_log_text(family, 60),
        sanitize_log_text(fallback, 120),
    )
    return fallback


# ── Benchmark caching (improvement #13) ───────────────────────────────────────

_benchmark_cache: dict[str, dict[str, float]] = {}  # model → {tps, timestamp}
_BENCH_CACHE_TTL = 3600.0  # 1 hour


async def get_model_benchmark(model: str, force: bool = False) -> dict[str, float] | None:
    """Get cached benchmark (TPS) for a model, or run one if stale."""
    now = time.time()
    cached = _benchmark_cache.get(model)
    if cached and not force and (now - cached.get("timestamp", 0)) < _BENCH_CACHE_TTL:
        return cached

    # Run a quick benchmark via CLI (non-blocking for the caller)
    try:
        result = await asyncio.to_thread(
            subprocess.run,
            ["docker", "model", "bench", "--json", "--concurrency", "1", "--duration", "10s", model],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode == 0:
            data = json.loads(result.stdout)
            tps = 0.0
            if isinstance(data, list) and data:
                tps = data[0].get("tokens_per_second", 0)
            elif isinstance(data, dict):
                tps = data.get("tokens_per_second", 0)
            _benchmark_cache[model] = {"tps": tps, "timestamp": now}
            return _benchmark_cache[model]
    except Exception as exc:
        logger.debug("DMR benchmark failed (%s)", type(exc).__name__)
    return None


# ── Admin runtime overrides (keep-alive / speculative decoding) ─────────────
#
# _configure REPLACES the whole BackendConfiguration, and the canonical
# config is re-pushed on a ~60s TTL (_ensure_model_configured) by EVERY
# uvicorn/celery process.  An admin override that only lived in one
# request's POST body was therefore wiped within a minute, and the old
# per-process "already configured" sets turned a re-apply into a silent
# no-op.  Overrides are now persisted per model (Redis hash shared by all
# workers, local mirror as fallback) and merged into every payload.

_OVERRIDES_KEY = "dmr:config_overrides"
_OVERRIDE_FIELDS = ("keep_alive", "speculative")
_OVERRIDE_STORE_BACKOFF = 30.0  # seconds to skip Redis after a failure

_keep_alive_endpoint_warned: set[str] = set()


def _redis_client() -> Any:
    import redis.asyncio as aioredis

    return aioredis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=0.5,
        socket_timeout=0.5,
    )


def _override_store_available() -> bool:
    return time.monotonic() >= _state.override_store_down_until


def _mark_override_store_down() -> None:
    _state.override_store_down_until = time.monotonic() + _OVERRIDE_STORE_BACKOFF


async def _get_model_overrides(model: str) -> dict[str, Any]:
    """Persisted admin overrides for a model ({} when none).

    Reads the shared Redis hash so an override set via one worker reaches
    every worker's periodic re-push; falls back to the local mirror when
    Redis is unreachable.
    """
    if _override_store_available():
        try:
            r = _redis_client()
            try:
                raw = await r.hget(_OVERRIDES_KEY, model)
            finally:
                await r.aclose()
            if raw:
                data = json.loads(raw)
                if isinstance(data, dict):
                    data = {k: v for k, v in data.items() if k in _OVERRIDE_FIELDS}
                    _state.overrides[model] = data
                    return dict(data)
            else:
                _state.overrides.pop(model, None)
                return {}
        except Exception as exc:
            _mark_override_store_down()
            logger.debug("DMR override store read failed (%s)", type(exc).__name__)
    return dict(_state.overrides.get(model) or {})


async def _set_model_override(model: str, field: str, value: Any) -> None:
    """Persist one override field for a model (None removes it)."""
    current = dict(_state.overrides.get(model) or {})
    if _override_store_available():
        try:
            r = _redis_client()
            try:
                raw = await r.hget(_OVERRIDES_KEY, model)
                if raw:
                    stored = json.loads(raw)
                    if isinstance(stored, dict):
                        current = {k: v for k, v in stored.items() if k in _OVERRIDE_FIELDS}
                if value is None:
                    current.pop(field, None)
                else:
                    current[field] = value
                if current:
                    await r.hset(_OVERRIDES_KEY, model, json.dumps(current))
                else:
                    await r.hdel(_OVERRIDES_KEY, model)
            finally:
                await r.aclose()
        except Exception as exc:
            _mark_override_store_down()
            logger.debug("DMR override store write failed (%s)", type(exc).__name__)
            if value is None:
                current.pop(field, None)
            else:
                current[field] = value
    else:
        if value is None:
            current.pop(field, None)
        else:
            current[field] = value
    if current:
        _state.overrides[model] = current
    else:
        _state.overrides.pop(model, None)


async def clear_model_overrides(model: str) -> None:
    """Drop all admin overrides for a model; canonical config applies again."""
    for field in _OVERRIDE_FIELDS:
        await _set_model_override(model, field, None)
    await _ensure_model_configured(model, force=True)


async def _post_configure(model: str, body: dict[str, Any]) -> int | None:
    """POST a full config body to /engines/_configure; returns HTTP status."""
    try:
        client = await _get_client()
        resp = await client.post(f"{_dmr_base_url()}/engines/_configure", json=body, timeout=5.0)
    except Exception as exc:
        logger.debug("DMR _configure %s failed (%s)", sanitize_log_text(model, 120), type(exc).__name__)
        return None
    if resp.status_code in (200, 202):
        _state.configured[model] = time.monotonic()
    else:
        logger.debug("DMR _configure %s -> HTTP %s", sanitize_log_text(model, 120), resp.status_code)
    return resp.status_code


async def configure_keep_alive(model: str, keep_alive: str = "5m") -> None:
    """Set keep-alive for a model so it stays loaded between requests.

    The override is persisted per model and merged into every subsequent
    _configure payload (including the periodic canonical re-push), so it
    survives the ~60s re-send, unloads and other workers.  Always re-sent:
    re-applying the same value after a runner restart must not be a no-op.

    Args:
        model: Model identifier (e.g. 'ai/qwen3:8b-q4_K_M')
        keep_alive: Duration string ('5m', '1h', '0' for immediate unload, '-1' for forever)
    """
    await _set_model_override(model, "keep_alive", keep_alive)
    body = await _build_configure_body(model)
    status = await _post_configure(model, body)
    if status in (200, 202):
        logger.info("DMR: keep_alive=%s configured for %s", sanitize_log_text(keep_alive, 20), sanitize_log_text(model, 120))
    elif status == 404 and model not in _keep_alive_endpoint_warned:
        _keep_alive_endpoint_warned.add(model)
        logger.warning(
            "DMR: /engines/_configure returns 404 on this runner build — keep_alive for %s is owned by dmr-watchdog configs, not this call",
            sanitize_log_text(model, 120),
        )


# ── Speculative decoding (improvement #12) ────────────────────────────────────


async def configure_speculative_decoding(
    model: str,
    draft_model: str = "hf.co/Qwen/Qwen3-0.6B-GGUF",
) -> None:
    """Configure speculative decoding: use a small draft model to speed up a larger one.

    The draft model proposes tokens that the target model verifies, giving
    1.5-2x speedup on compatible hardware.  Persisted per model and merged
    into every _configure payload (see configure_keep_alive); undo with
    clear_model_overrides().

    NOTE: as of llama.cpp b9879/72874f559 the Qwen3-0.6B GGUF draft crashes the
    runner (``vector::_M_range_check`` during draft load), taking the target
    model offline until the draft config is removed.  Verify on the host before
    enabling in production.

    Sent over HTTP via /engines/_configure (the container has no docker CLI).
    """
    await _set_model_override(model, "speculative", {"draft_model": draft_model})
    body = await _build_configure_body(model)
    status = await _post_configure(model, body)
    if status in (200, 202):
        logger.info("DMR: speculative decoding configured")


# ── Model warm-up (improvement #5) ───────────────────────────────────────────

_warmup_lock = asyncio.Lock()


def reset_warmup() -> None:
    """Allow warmup_models() to run again (used by the admin warmup endpoint)."""
    _state.warmup_done = False


def is_warmup_done() -> bool:
    """Whether the startup warmup pass has completed (or been marked done)."""
    return _state.warmup_done


_WARMUP_LOCK_KEY = "dmr:warmup_lock"
_WARMUP_LOCK_TTL = 180  # seconds — safety net if the holder dies mid-warmup

# Compare-and-delete: only the holder's token releases the lock.
_RELEASE_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


async def _try_acquire_warmup_lock() -> bool:
    """Distributed lock so only one uvicorn worker runs warmup.

    The API runs --workers 4 and every worker calls on_startup — without
    this lock each queues its own model-load storm on the shared GPU.
    The holder releases it when warmup finishes (_release_warmup_lock) so a
    restart inside the TTL window still warms.
    """
    token = uuid.uuid4().hex
    try:
        r = _redis_client()
        try:
            acquired = bool(await r.set(_WARMUP_LOCK_KEY, token, nx=True, ex=_WARMUP_LOCK_TTL))
        finally:
            await r.aclose()
    except Exception:
        return True  # Redis unreachable — degrade to per-process warmup
    if acquired:
        _state.warmup_lock_token = token
    return acquired


async def _release_warmup_lock() -> None:
    """Release the warmup lock if this process holds it (best effort)."""
    token = _state.warmup_lock_token
    if not token:
        return
    _state.warmup_lock_token = None
    try:
        r = _redis_client()
        try:
            await r.eval(_RELEASE_LOCK_LUA, 1, _WARMUP_LOCK_KEY, token)
        finally:
            await r.aclose()
    except Exception as exc:
        logger.debug("DMR warmup lock release failed (%s)", type(exc).__name__)


async def warmup_models(*, force: bool = False) -> None:
    """Pre-load frequently-used models into VRAM on startup.

    Sends a trivial prompt to each model so they're loaded and ready
    for the first real request.  Runs in background, non-blocking.

    VRAM-aware: on 8GB GPUs, only warm the text model (largest, most used).
    The tiny model (smollm3, ~2GB) loads quickly on first request.
    Vision model is only warmed if there's enough VRAM headroom.
    ``force`` bypasses the distributed lock (admin-triggered re-warm).
    """
    if _state.warmup_done:
        return
    async with _warmup_lock:
        if _state.warmup_done:
            return
        _state.warmup_done = True

        if not await _check_dmr_health():
            logger.info("DMR warmup skipped — API offline")
            return

        if not force and not await _try_acquire_warmup_lock():
            logger.info("DMR warmup skipped — another worker holds the lock")
            return

        try:
            await _warm_models_locked()
        finally:
            await _release_warmup_lock()


async def _warm_models_locked() -> None:
    """Warm-up body; runs while holding the warmup lock (or forced)."""
    # NOTE: do NOT call apply_best_practice_configs() here — every
    # /engines/_configure triggers a background PRELOAD of that model
    # (model-runner http_handler.go), so configuring the whole table
    # stampedes N simultaneous cold loads per worker process. Canonical
    # configs for the models actually warmed are pushed lazily by
    # _ensure_model_configured inside _call_dmr_chat_internal below;
    # dmr-watchdog covers the runner-restart case (staggered, one model
    # per tick).

    # Always warm the mid instruct (chatbots + short-form platform copy,
    # latency-critical, ~2.7GB resident). The 8B text model only joins
    # when the shared GPU genuinely has room — DMR doesn't auto-unload
    # (docker/model-runner#1014), so warming both while ComfyUI holds
    # VRAM guarantees the 8B load aborts and wastes the keep-alive slot.
    primary = getattr(settings, "DMR_MID_MODEL", "") or getattr(settings, "DMR_TINY_MODEL", "")
    models_to_warm = [m for m in [primary] if m]

    # Rough resident-size estimates (MiB, weights + KV at configured ctx)
    _WARM_ESTIMATE = {"8b": 5500, "4b": 2700, "vl": 5000, "embedding": 1200, "smollm3": 2000, "3.2": 2200}

    def _est(model: str) -> int:
        low = model.lower()
        return next((v for k, v in _WARM_ESTIMATE.items() if k in low), 3000)

    vram = await _get_vram_info()
    if not vram:
        # Unmeasurable VRAM is NOT unlimited: queueing the 8B + vision
        # loads blind on a shared 8GB card is exactly the OOM storm the
        # budget exists to prevent. Warm only the mid/small model.
        logger.info("DMR warmup: VRAM unmeasurable — warming only %s", sanitize_log_text(primary, 120))
        budget_mb = 0
    else:
        budget_mb = vram.get("free", 0) - _est(primary)

    # llama3.2 (carousel/NLP copy, ~2.2GB) co-resides with the pinned mid
    # model by design — it's also the most damaging cold-load since real
    # traffic hits it only during pipelines. Warm it ahead of the 8B.
    carousel = next((m for m in _KEEP_WARM_EXTRA if m not in models_to_warm), None)
    if carousel and budget_mb >= _est(carousel):
        models_to_warm.append(carousel)
        budget_mb -= _est(carousel)

    # 8B text model only when the shared GPU has room after the mid model —
    # DMR doesn't auto-unload (docker/model-runner#1014), so warming both
    # while ComfyUI holds VRAM just queues doomed loads.
    text_model = settings.DMR_TEXT_MODEL
    if text_model not in models_to_warm:
        if budget_mb >= _est(text_model) + 1000:  # +1GB headroom
            models_to_warm.append(text_model)
            budget_mb -= _est(text_model)
        else:
            logger.info(
                "DMR warmup: skipping %s — only %dMB free after mid model",
                text_model,
                budget_mb,
            )

    # Vision model is large — only warm on the leftover budget
    vision = settings.DMR_VISION_MODEL
    if budget_mb >= _est(vision) + 1000:
        models_to_warm.append(vision)

    for model in models_to_warm:
        try:
            # Send a trivial prompt to trigger model load —
            # _call_dmr_chat_internal re-pushes the canonical config
            # via _ensure_model_configured before the request.
            await _call_dmr_chat_internal(
                "Hi",
                model_override=model,
                max_tokens=5,
                timeout=60.0,
                _skip_health_check=True,
            )
            logger.info("DMR warmup: %s loaded", model)
        except Exception as exc:
            logger.debug("DMR warmup failed for %s (%s)", model, type(exc).__name__)


# ── Keep-warm tier (periodic refresh) ──────────────────────────────────────────
#
# Startup warmup only loads models once — afterwards keep_alive expiry evicts
# them. The beat task `keep_warm_dmr_models` pings the warm set every ~90s so
# its keep_alive timers never lapse between real calls.
#
# The warm set is now just the 0.6B embedding model (~0.7GB) — see
# _keep_warm_models for the 2026-10-28 de-pinning rationale. The mid 4B
# (~2.7GB) still rides a 30m keep_alive by design (chatbot latency); the 8B,
# vision, and tiny models stay cold with 60s-2m TTLs. On a RAM-squeezed host,
# transient loads — not this warm set — are the pressure source; the
# DevOptimizer dmr-ram-guard task evicts non-pinned residents when the host
# dives under ~1.5GB free.
_KEEP_WARM_EXTRA = ("ai/llama3.2",)


def _keep_warm_models() -> list[str]:
    # Only the 0.6B embedding model stays warm — it serves every recall/
    # remember() call and costs trivial VRAM. Mid-4B + llama3.2 (~7GB
    # combined) were being held resident, saturating VRAM to 95% and
    # cascading into cold-start stalls + daemon instability (2026-10-28).
    # Big models unload when idle; the 30s fail-fast embedding bound +
    # Cloudflare fallback already covers calls that arrive cold.
    return [m for m in (settings.DMR_EMBEDDING_MODEL,) if m]


async def _running_dmr_models() -> set[str]:
    """Normalized refs of models currently loaded in the runner (/api/ps)."""
    try:
        client = await _get_client()
        resp = await client.get(f"{_dmr_base_url()}/api/ps", timeout=5.0)
        if resp.status_code != 200:
            return set()
        return {str(m.get("name", "")).lower().replace("hf.co/", "huggingface.co/") for m in resp.json().get("models") or []}
    except Exception:
        return set()


def _is_resident(model: str, running: set[str]) -> bool:
    norm = model.lower().replace("hf.co/", "huggingface.co/")
    return any(norm in r for r in running)


async def keep_warm_models() -> dict[str, Any]:
    """Ping the warm-tier models to refresh their keep_alive timers.

    Skips entirely while a media job owns the GPU — DMR models are evicted
    for media work anyway, and pinging a cold model there just queues a
    doomed load. Models that aren't currently resident are also skipped
    when VRAM is too tight to (re)load them.
    """
    if not await _check_dmr_health():
        return {"warmed": [], "skipped": [], "reason": "dmr_offline"}

    from app.services.gpu_arbiter import media_gpu_busy

    if await media_gpu_busy():
        return {"warmed": [], "skipped": [], "reason": "media_job"}

    running = await _running_dmr_models()
    warmed: list[str] = []
    skipped: list[str] = []
    for model in _keep_warm_models():
        if not _is_resident(model, running) and not await _has_vram_for_model(model):
            skipped.append(model)
            continue
        try:
            await _call_dmr_chat_internal(
                "ping",
                model_override=model,
                max_tokens=1,
                timeout=60.0,
                _skip_health_check=True,
            )
            warmed.append(model)
        except Exception as exc:
            logger.debug("DMR keep-warm failed for %s (%s)", model, type(exc).__name__)
            skipped.append(model)
    if warmed:
        logger.debug("DMR keep-warm: refreshed %s", ", ".join(warmed))
    return {"warmed": warmed, "skipped": skipped}


# ── Best-practice configuration (applied on startup) ────────────────────────────

# Best-practice runtime configs per model.
# Applied via POST /engines/_configure (docker CLI is absent in the
# container) to ensure optimal performance on the RTX 3070 8GB VRAM laptop.
#
# Key decisions (based on llama.cpp + Qwen3 best practices):
# - Context size 8192: enough for bot conversations with memory + brand RAG
# - n-gpu-layers 0 on EVERY model — the whole fleet runs CPU. Rationale
#   (2026-10-08): DMR's llama.cpp backend hardcodes "-ngl 999" (see
#   NewDefaultLlamaCppConfig in docker/model-runner) which disables
#   llama.cpp's --fit auto-spill, so every GPU load races the Windows
#   desktop for the shared 8GB card — the all-day 502/timeout storm.
#   CPU inference is slower but deterministic: 4B ~15-25 tok/s means a
#   generation completes in ~30-60s instead of never. Revisit if the
#   GPU ever becomes dedicated (e.g. desktop idle hours or a second card).
# - threads 8: match physical CPU cores
# - batch-size 1024: faster prompt processing
# - flash-attn on: reduces KV cache memory, speeds long contexts
# - keep-alive 5m: shorter than 10m to free VRAM faster on 8GB card
# - think mode for qwen3: enables reasoning mode (qwen3 is a thinking model)

_BEST_PRACTICE_CONFIGS: dict[str, dict[str, Any]] = {
    # 8B thinking model — long-form + schema. keep_alive 2m: the 8B serves
    # content bursts only (chatbots run on the mid model). At ~5.5GB it
    # cannot co-reside with the pinned 4B, so a short residency bounds the
    # window where it starves smaller models off the card; the eviction
    # path in _free_gpu_memory handles handoffs cleanly.
    # ctx 6144 leaves headroom for KV on the 8GB card.
    "ai/qwen3:8b-q4_K_M": {
        "context_size": 6144,
        "keep_alive": "2m",
        "think": True,
        "runtime_flags": ["--n-gpu-layers", "0", "--threads", "8", "--batch-size", "1024", "--flash-attn", "on"],
    },
    # 4B non-thinking instruct — short-form platform copy + ALL chatbots.
    # Pinned warm (30m): chatbot replies are latency-critical and arrive at
    # random intervals — a cold 4B load costs ~20-40s per reply. ~2.7GB
    # resident incl. KV at ctx 4096 still leaves room for llama3.2 (2.2GB),
    # smollm3 (2GB) and the embedding model (1.2GB) to co-load — the most
    # common small-model traffic — without eviction.
    "hf.co/unsloth/Qwen3-4B-Instruct-2507-GGUF:Q4_K_M": {
        "context_size": 4096,
        "keep_alive": "30m",
        # n-gpu-layers 0 — CPU-pinned like the rest of the fleet. DMR's
        # llama.cpp backend injects "-ngl 999" unconditionally (hardcoded
        # in NewDefaultLlamaCppConfig) which both disables llama.cpp's
        # --fit auto-spill AND makes GPU residency race the Windows
        # desktop for the shared 8GB card — the observed 502/timeout
        # storm of 2026-10-08. CPU inference on a 4B is ~15-25 tok/s:
        # slower, but a chatbot/post reply always completes.
        "runtime_flags": ["--n-gpu-layers", "0", "--threads", "8", "--batch-size", "1024", "--flash-attn", "on"],
    },
    # Carousel copy + NLP checker — ~2.2GB, co-resides with the pinned 4B.
    # ctx 4096 (was 8192): slide copy and plain-English rewrites are short
    # prompts; llama.cpp KV sizing (~100-500MB per 1K tokens) made 8192
    # waste ~0.5-1GB that pushed co-residency over the edge.
    # n-gpu-layers 0 + batch 512: CPU-pinned like the rest of the fleet —
    # synced with the watchdog canonical config 2026-10-08 (code config had
    # drifted: it was the only model still requesting GPU + batch 1024).
    "ai/llama3.2": {
        "context_size": 4096,
        "keep_alive": "2m",
        "runtime_flags": ["--n-gpu-layers", "0", "--threads", "8", "--batch-size", "512", "--flash-attn", "on"],
    },
    # Vision QA — ~5GB, the largest co-residency offender on the card.
    # Media QA runs in short bursts (caption-match checks after image
    # generation); 90s covers a QA batch then releases before the next
    # model family needs the card.
    "ai/qwen3-vl": {
        "context_size": 4096,
        "keep_alive": "90s",
        "runtime_flags": ["--n-gpu-layers", "0", "--threads", "8", "--batch-size", "512", "--flash-attn", "on"],
    },
    # Qwen3-Embedding-0.6B — same family + 1024 dims as the 8B it replaced,
    # but ~0.7GB instead of ~4.7GB: the 8B was the single largest storm
    # contributor on the 8GB card (docker/model-runner has no VRAM
    # admission control — concurrent spawns OOM each other). Calls arrive
    # in bursts (similarity search, dedupe checks); unload quickly so it
    # never lingers through the next media job or model switch.
    # n-gpu-layers 0: a 0.6B embedding model is CPU-fast for short texts —
    # keeping it off the card removes ~0.7GB of fleet churn and one whole
    # load/evict cycle per content pipeline call (observed 2026-10-08: the
    # keep-warm+pipeline mix wedged the scheduler at 8/8GB used).
    # context_size 8192 must stay in sync with the dmr-watchdog payload —
    # /engines/_configure replaces the whole config, so omitting it here
    # would restore the native 262144 ctx (~oversized KV allocation) on the
    # next backend push.
    "hf.co/Qwen/Qwen3-Embedding-0.6B-GGUF": {  # keep_alive raised 60s→15m: 0.6B model, reload on every recall otherwise
        "context_size": 8192,
        "keep_alive": "15m",
        "mode": "embedding",
        "runtime_flags": ["--n-gpu-layers", "0", "--threads", "8"],
    },
    # Tiny model — sub-200-char prompts + last-resort generation fallback.
    # ctx 4096 on CPU (was 2048 on GPU): the VRAM fail-over path routes
    # full-size prompts here — 2048 overflowed them (observed 502:
    # "request 4047 tokens exceeds context size 2048"). On CPU the KV
    # cost is RAM, not VRAM, so the larger context is free.
    # n-gpu-layers 0: prompts routed here are trivially small — CPU
    # latency is identical in practice and ~2GB of VRAM contention
    # disappears from the load/evict cycle.
    "ai/smollm3": {
        "context_size": 4096,
        "keep_alive": "60s",
        "runtime_flags": ["--reasoning-budget", "0", "--n-gpu-layers", "0", "--threads", "4", "--batch-size", "512", "--flash-attn", "on"],
    },
    # LoRA-tuned media-prompt expander (DMR_MEDIA_MODEL) — occasional use
    # in the image/video pre-publish path. n-gpu-layers 0 is mandatory:
    # `docker model package` bakes "-ngl 999" + the GGUF's native 262144
    # ctx into defaults (~36GiB KV → OOM on the shared 8GB card), and the
    # docker-model configure CLI cannot override ngl — only this table's
    # runtime-flags via /engines/_configure can. keep_alive 5m: evicts
    # quickly so it never lingers through a ComfyUI job.
    "cloudless/qwen3-4b-media:latest": {
        "context_size": 4096,
        "keep_alive": "5m",
        "runtime_flags": ["--n-gpu-layers", "0", "--threads", "8", "--batch-size", "512", "--flash-attn", "on"],
    },
}

# DMR model configs live in the runner's memory and are wiped when the model
# unloads (keep-alive expiry) or the runner restarts — so configs are pushed
# on a short TTL via _ensure_model_configured, not just once at startup.
_CONFIGURE_TTL = 60.0  # seconds


def _configure_payload(model: str) -> dict[str, Any] | None:
    """Build a POST /engines/_configure body for a model's canonical config.

    Schema mirrors scheduling.ConfigureRequest: hyphenated keys
    (context-size, runtime-flags), keep_alive as a Go duration string,
    thinking via llamacpp.reasoning-budget (-1 = unlimited, same as
    `docker model configure --think`).
    """
    cfg = _BEST_PRACTICE_CONFIGS.get(model)
    if cfg is None:  # tolerate short refs (e.g. "qwen3:8b-q4_K_M")
        norm = model.lower().removeprefix("docker.io/").removeprefix("huggingface.co/")
        cfg = next(
            (c for k, c in _BEST_PRACTICE_CONFIGS.items() if k.lower() in norm or norm in k.lower()),
            None,
        )
    if not cfg:
        return None
    body: dict[str, Any] = {"model": model}
    if "context_size" in cfg:
        body["context-size"] = cfg["context_size"]
    if "keep_alive" in cfg:
        body["keep_alive"] = cfg["keep_alive"]
    if cfg.get("mode"):
        body["mode"] = cfg["mode"]
    if cfg.get("think"):
        body["llamacpp"] = {"reasoning-budget": -1}
    if cfg.get("runtime_flags"):
        body["runtime-flags"] = cfg["runtime_flags"]
    return body


def _model_is_cpu_pinned(model: str) -> bool:
    """True when the model's canonical config requests n-gpu-layers 0.

    CPU-pinned models never touch VRAM — the entire insufficient-VRAM gate
    and GPU-heal path (unload all runners, free ComfyUI caches) is not just
    useless for them but actively harmful: it evicts the very runner mid
    CPU load and frees ComfyUI caches for zero benefit (observed 2026-10-08:
    the heal fired while an 8B draft was loading and restarted it twice).
    """
    cfg = _BEST_PRACTICE_CONFIGS.get(model)
    if cfg is None:
        norm = model.lower().removeprefix("docker.io/").removeprefix("huggingface.co/")
        cfg = next(
            (c for k, c in _BEST_PRACTICE_CONFIGS.items() if k.lower() in norm or norm in k.lower()),
            None,
        )
    flags = cfg.get("runtime_flags") if cfg else None
    if not flags:
        return False
    joined = " ".join(str(f) for f in flags)
    return "--n-gpu-layers 0" in joined or "--n-gpu-layers=0" in joined or "-ngl 0" in joined or "-ngl=0" in joined


def _merge_overrides(body: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Overlay persisted admin overrides onto a canonical _configure body."""
    merged = dict(body)
    if overrides.get("keep_alive") is not None:
        merged["keep_alive"] = overrides["keep_alive"]
    if overrides.get("speculative"):
        merged["speculative"] = dict(overrides["speculative"])
    return merged


async def _build_configure_body(model: str) -> dict[str, Any]:
    """Full _configure body: canonical config + persisted admin overrides.

    _configure replaces the whole BackendConfiguration, so every push —
    periodic canonical re-send, heal path, admin override — must carry
    both, or one silently wipes the other.
    """
    base = _configure_payload(model) or {"model": model}
    return _merge_overrides(base, await _get_model_overrides(model))


async def _ensure_model_configured(model: str, *, force: bool = False) -> None:
    """Push the runtime config (canonical + overrides) via HTTP _configure.

    No-op for unlisted models without overrides and when re-applied within
    _CONFIGURE_TTL; pass force=True on the failure-recovery path since an
    unload or runner restart may have wiped the in-memory config.
    """
    now = time.monotonic()
    if not force and (now - _state.configured.get(model, 0.0)) < _CONFIGURE_TTL:
        return
    if _configure_payload(model) is None and not await _get_model_overrides(model):
        return
    await _post_configure(model, await _build_configure_body(model))


async def apply_best_practice_configs() -> None:
    """Apply best-practice DMR configurations via the HTTP _configure endpoint.

    Uses POST /engines/_configure (not `docker model configure`) because the
    API container has no docker CLI — the old subprocess path silently
    no-op'd here and configs only ever landed via dmr-watchdog. Idempotent
    per-process; per-request _ensure_model_configured keeps them alive
    across model unloads and runner restarts.
    """
    if getattr(apply_best_practice_configs, "_done", False):
        return
    apply_best_practice_configs._done = True  # type: ignore[attr-defined]

    for model in _BEST_PRACTICE_CONFIGS:
        await _ensure_model_configured(model, force=True)


# ── Core chat with retry + CLI fallback (improvements #1, #4, #7, #9) ──────────


async def _call_dmr_chat_internal(
    prompt: str,
    *,
    model_override: str | None = None,
    system: str | None = None,
    max_tokens: int | None = None,
    temperature: float = 0.7,
    top_p: float = 1.0,
    top_k: int | None = None,
    schema: dict | None = None,
    tools: list[dict] | None = None,
    stream: bool = False,
    timeout: float = 180.0,
    platform: str | None = None,
    allow_cold_timeout_extension: bool = True,
    _skip_health_check: bool = False,
) -> dict[str, Any]:
    """Internal DMR chat call with retry, CLI fallback, streaming, and tool calling.

    Returns:
        {"text": str} for plain text responses
        {"json": dict} for schema/JSON responses
        {"tool_calls": list} for tool-calling responses
        {"stream": async_generator} for streaming responses
    """
    # GPU arbitration: if a media job owns the card, wait for it to finish
    # instead of loading into a full card (one-model-in-VRAM policy).
    from app.services.gpu_arbiter import await_media_idle

    await await_media_idle()

    # Improvement #6: per-request model routing (platform-aware)
    model = _select_model_by_complexity(prompt, schema, model_override, platform)

    # Improvement #2: pre-flight health check
    if not _skip_health_check and not await _check_dmr_health():
        # Improvement #1: CLI fallback
        logger.info("DMR API offline — falling back to CLI")
        cli_result = _dmr_cli_run(model, prompt, timeout=int(timeout))
        if cli_result is not None:
            if schema:
                return _parse_json_response(cli_result)
            return {"text": cli_result}
        raise ConnectionError("DMR is offline (both API and CLI fallback failed)")

    # Build the system prompt
    sys_prompt = system or ("You are a helpful assistant. When asked to return JSON, output only valid JSON — no markdown, no explanation.")
    user_msg = prompt
    if schema:
        user_msg += "\n\nIMPORTANT: Return ONLY valid JSON matching the requested structure. No markdown code blocks."
        user_msg += " /no_think"
    elif "qwen3" in model.lower():
        # Qwen3 thinks by default even for chat — suppress so replies don't
        # contain reasoning blocks (think tags are also stripped below).
        user_msg += " /no_think"

    messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_msg},
    ]
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "top_p": top_p,
    }
    if top_k is not None:
        payload["top_k"] = top_k
    if max_tokens:
        payload["max_tokens"] = max_tokens
    else:
        payload["max_tokens"] = 4096
    if schema:
        payload["response_format"] = {"type": "json_object"}
    # Improvement #9: tool calling support
    if tools:
        payload["tools"] = tools

    # Improvement #11: VRAM-aware routing
    if not await _has_vram_for_model(model):
        # Free BOTH sources of pressure: other resident DMR runners AND
        # ComfyUI's cached checkpoints (ComfyUI has no cache TTL — weights
        # stay resident after every render until explicitly freed, which is
        # what wedged generate-content 2026-10-05: embedding + chat loads
        # blocked behind a full card until the caller's timeout).
        logger.warning("DMR: insufficient VRAM — freeing GPU")
        await _free_gpu_memory()
        if not await _has_vram_for_model(model):
            # Queued loads can't be evicted (loader.go: Unload only touches
            # running runners) — wait for the spawn storm to drain, then
            # reclaim whatever resident runners it left behind.
            if await _wait_for_queue_drain(model):
                await _free_gpu_memory()
        if not await _has_vram_for_model(model):
            # Fall back to tiny model
            tiny = settings.DMR_TINY_MODEL
            if await _has_vram_for_model(tiny):
                logger.warning("DMR: falling back to tiny model")
                payload["model"] = tiny
                model = tiny

    # Re-push the canonical runtime config — DMR drops it on model unload
    # (keep-alive expiry) and runner restart (docker/model-runner#726).
    await _ensure_model_configured(model)

    # Cold-load aware timeout: a non-resident model pays the full
    # GGUF→VRAM load (multi-minute for the 8B on WSL2), which the default
    # 30s non-schema timeout can never span — the "cold-start retry" then
    # burned both attempts and fell back. Stretch the timeout only when
    # the target model isn't resident; warm calls keep the caller's
    # tight timeout so a wedged runner still fails fast. Callers with a hard
    # wall-clock budget (notably the publish quality gate) disable the
    # extension so the provider fallback chain gets a chance to run.
    cold_timeout = float(getattr(settings, "DMR_COLD_TIMEOUT", 240.0))
    if allow_cold_timeout_extension and cold_timeout > timeout and not _is_resident(model, await _running_dmr_models()):
        logger.info("DMR: %s not resident — cold-load timeout %.0fs", sanitize_log_text(model, 120), cold_timeout)
        timeout = cold_timeout

    # Improvement #7: streaming support
    if stream:
        return {"stream": _stream_dmr_chat(payload, timeout)}

    url = f"{settings.DMR_URL}/chat/completions"

    # Improvement #4: retry on cold-start timeout
    last_exc: Exception | None = None
    sem = _get_semaphore()
    from app.services.gpu_arbiter import dmr_slot

    # In-process semaphore + cluster-wide FIFO slot held across the whole
    # retry cycle: the runner sees exactly one request at a time, so model
    # loads never queue head-of-line on the 8GB card, and heal+retry stays
    # atomic (a competitor can't slip a different model in mid-heal).
    async with sem, dmr_slot():
        for attempt in range(2):  # 1 retry
            try:
                client = await _get_client()
                resp = await client.post(url, json=payload, timeout=timeout)
                if resp.status_code != 200:
                    body = resp.text[:400]
                    _invalidate_health_cache()
                    if attempt == 0 and _RUNNER_LOAD_RE.search(body):
                        # Runner failed to start (typically CUDA OOM while DMR
                        # held another model resident or the in-memory config
                        # was wiped) — free VRAM, re-push config, then retry.
                        # Skipped for CPU-pinned models: their loads don't
                        # need VRAM, and unload-all would abort the in-flight
                        # CPU load we're about to retry.
                        logger.warning("DMR runner load failed for %s — healing GPU state", sanitize_log_text(model, 120))
                        if not _model_is_cpu_pinned(model):
                            await _free_gpu_memory()
                        await _ensure_model_configured(model, force=True)
                    raise ConnectionError(f"DMR error {resp.status_code}: {body}")

                data = resp.json()
                msg = data["choices"][0]["message"]
                content = msg.get("content") or msg.get("reasoning_content") or ""

                # Tool calling response
                if msg.get("tool_calls"):
                    return {"tool_calls": msg["tool_calls"], "text": _strip_think_tags(content)}

                if schema:
                    return _parse_json_response(content)
                return {"text": _strip_think_tags(content)}

            except (httpx.TimeoutException, httpx.TransportError, ConnectionError) as exc:
                # TransportError covers ConnectError AND RemoteProtocolError —
                # a llama-server that dies mid-request (OOM during load, evicted
                # while serving) surfaces as "Server disconnected without
                # sending a response" and must heal+retry, not 500 the caller.
                last_exc = exc
                if attempt == 0:
                    # Cold-start retry: model is now loading, wait and retry.
                    # A timeout can also mean the load is blocked behind a
                    # saturated card — free VRAM before retrying so the second
                    # attempt isn't doomed to the same hang.
                    logger.info("DMR cold-start retry (attempt %s)", attempt + 1)
                    if isinstance(exc, httpx.TimeoutException | httpx.RemoteProtocolError):
                        # CPU-pinned loads time out from slow CPU, not VRAM —
                        # freeing GPU here only kills the in-flight load.
                        if not _model_is_cpu_pinned(model):
                            await _free_gpu_memory()
                    await asyncio.sleep(2.0)
                    continue
                _invalidate_health_cache()
                # Improvement #1: CLI fallback on connection failure
                if isinstance(exc, httpx.ConnectError | ConnectionError):
                    logger.info("DMR API failed — falling back to CLI")
                    cli_result = _dmr_cli_run(model, prompt, timeout=int(timeout))
                    if cli_result is not None:
                        if schema:
                            return _parse_json_response(cli_result)
                        return {"text": cli_result}
                # repr(): httpx.TimeoutException stringifies to "" — the
                # exception type is the only diagnostic the caller gets.
                raise ConnectionError(f"DMR failed after retry: {exc!r}") from exc
            except Exception as exc:
                last_exc = exc
                raise

    raise ConnectionError(f"DMR failed after retries: {last_exc}")  # pragma: no cover — the last attempt always raises inside the loop


async def _stream_dmr_chat(payload: dict, timeout: float):
    """Stream chat completion tokens from DMR (improvement #7).

    Yields content chunks as they arrive (SSE format). The slot is held
    inside the generator — callers create it lazily, so gating in
    _call_dmr_chat_internal would release before the first POST.
    """
    url = f"{settings.DMR_URL}/chat/completions"
    payload = {**payload, "stream": True}
    client = await _get_client()
    from app.services.gpu_arbiter import await_media_idle, dmr_slot

    await await_media_idle()
    async with _get_semaphore(), dmr_slot():
        async with client.stream("POST", url, json=payload, timeout=timeout) as resp:
            if resp.status_code != 200:
                _invalidate_health_cache()
                raise ConnectionError(f"DMR stream error {resp.status_code}")
            async for line in resp.aiter_lines():
                if line.startswith("data: "):
                    data_str = line[6:]
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                        delta = chunk.get("choices", [{}])[0].get("delta", {})
                        content = delta.get("content")
                        if content:
                            yield content
                    except json.JSONDecodeError:
                        continue


# ── Public chat API ──────────────────────────────────────────────────────────


async def call_dmr_chat(
    prompt: str,
    *,
    schema: dict | None = None,
    model_override: str | None = None,
    max_tokens: int | None = None,
    system: str | None = None,
    tools: list[dict] | None = None,
    stream: bool = False,
    temperature: float = 0.7,
    top_p: float = 1.0,
    top_k: int | None = None,
    platform: str | None = None,
    timeout: float | None = None,
    allow_cold_timeout_extension: bool = True,
) -> dict[str, Any]:
    """Call DMR for chat completion with all improvements active.

    This is the main entry point for text inference via DMR.
    ``platform`` (e.g. "linkedin", "instagram") selects the content tier:
    long-form platforms → the 8B model, short-form → the mid instruct model.

    Returns:
        {"text": str} for plain text
        {"json": dict} for schema/JSON responses
        {"tool_calls": list, "text": str} for tool-calling responses
        {"stream": async_generator} for streaming responses
    """
    dmr_timeout = timeout if timeout is not None else (180.0 if schema else 30.0)
    return await _call_dmr_chat_internal(
        prompt,
        model_override=model_override,
        system=system,
        max_tokens=max_tokens,
        temperature=temperature,
        top_p=top_p,
        top_k=top_k,
        schema=schema,
        tools=tools,
        stream=stream,
        timeout=dmr_timeout,
        platform=platform,
        allow_cold_timeout_extension=allow_cold_timeout_extension,
    )


async def call_dmr_vllm_chat(
    prompt: str,
    *,
    system: str | None = None,
    model_override: str | None = None,
    max_tokens: int | None = None,
    temperature: float = 0.7,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """EXPERIMENTAL: chat via the vLLM backend on the GPU runner.

    vLLM serves safetensors models only (GGUF models belong to llama.cpp via
    call_dmr_chat). This path is manual-selection only — it is NOT in the
    automatic fallback chain. On an 8GB card vLLM runs at
    gpu-memory-utilization 0.25 (configured via the full model ref
    `docker.io/ai/smollm2-vllm:latest` — once a model has a runtime config,
    DMR resolves ONLY the full ref; short names 404). It still competes
    with llama.cpp-loaded GGUF models; keep one loaded at a time.
    """
    url = getattr(settings, "DMR_VLLM_URL", "") or ""
    if not url:
        raise ConnectionError("DMR vLLM backend is not configured (DMR_VLLM_URL)")
    model = _coerce_model_for_task(model_override, "text", "docker.io/ai/smollm2-vllm:latest")
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens or 4096,
    }
    client = await _get_client()
    from app.services.gpu_arbiter import dmr_slot

    async with _get_semaphore(), dmr_slot():
        resp = await client.post(f"{url}/chat/completions", json=payload, timeout=timeout)
    if resp.status_code != 200:
        raise ConnectionError(f"DMR vLLM error {resp.status_code}: {resp.text[:400]}")
    content = resp.json()["choices"][0]["message"].get("content") or ""
    return {"text": _strip_think_tags(content), "model": model, "backend": "vllm"}


# ── Embeddings ───────────────────────────────────────────────────────────────


async def call_dmr_embedding(
    text: str,
    model_override: str | None = None,
) -> list[float]:
    """Generate embeddings via DMR with CLI fallback and connection pooling."""
    from app.services.gpu_arbiter import await_media_idle

    await await_media_idle()
    model = _coerce_model_for_task(model_override, "embedding", settings.DMR_EMBEDDING_MODEL)

    if not await _check_dmr_health():
        raise ConnectionError("DMR is offline — embeddings unavailable via CLI fallback")

    await _ensure_model_configured(model)
    # Same VRAM gate as chat: a saturated card makes the load hang until the
    # HTTP timeout instead of failing fast into the Cloudflare fallback.
    if not await _has_vram_for_model(model):
        await _free_gpu_memory()
        if not await _has_vram_for_model(model):
            await _wait_for_queue_drain(model, max_wait=20.0)
    url = f"{settings.DMR_URL}/embeddings"
    try:
        client = await _get_client()
        from app.services.gpu_arbiter import dmr_slot

        # Embeddings are small and have a Cloudflare BGE-M3 fallback — a
        # 480s slot wait that ends unserialized is strictly worse than a
        # 30s bound that fails fast into the fallback.
        async with _get_semaphore(), dmr_slot(max_acquire_s=30.0, fail_on_timeout=True):
            resp = await client.post(
                url,
                json={"model": model, "input": text},
                timeout=60.0,
            )
        if resp.status_code == 200:
            return resp.json()["data"][0]["embedding"]
        _invalidate_health_cache()
        raise ConnectionError(f"DMR embedding error {resp.status_code}: {resp.text[:400]}")
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        _invalidate_health_cache()
        raise ConnectionError(f"DMR embedding connection error: {exc}") from exc


# ── Vision (improvement #8: consolidated) ────────────────────────────────────

# Formats llama.cpp's image decoder (stb_image) can read inline.
_VISION_SAFE_MIMES = frozenset({"jpeg", "jpg", "png", "gif", "bmp"})


def _flatten_alpha(img: Any) -> Any:
    """RGB copy of a PIL image with transparency composited onto white.

    A bare convert("RGB") drops the alpha channel and exposes whatever
    colour sits under transparent pixels (usually black), so logos and
    cut-outs reached the vision model as black blobs.
    """
    from PIL import Image

    has_alpha = img.mode in ("RGBA", "LA", "PA", "RGBa", "La") or ("transparency" in img.info)
    if not has_alpha:
        return img if img.mode == "RGB" else img.convert("RGB")
    rgba = img.convert("RGBA")
    background = Image.new("RGB", rgba.size, (255, 255, 255))
    background.paste(rgba, mask=rgba.getchannel("A"))
    return background


def _to_vision_safe_uri(image_data_uri: str) -> str:
    """Transcode unsupported data-URI formats (WebP, AVIF, ...) to PNG.

    The llama.cpp vision path decodes inline images with stb_image, which
    has no WebP/AVIF support — an undecodable URI reaches the model as
    empty pixels and it hallucinates a plausible caption for an image it
    never saw (observed live: WebP homepage -> "person dancing in a
    studio").  Transcode first so the model always sees real pixels.
    Transparency is flattened onto white.  CPU-bound — call it via
    asyncio.to_thread from async code.
    """
    m = re.match(r"data:image/([a-z0-9.+-]+);base64,(.*)", image_data_uri, re.S | re.I)
    if not m or m.group(1).lower() in _VISION_SAFE_MIMES:
        return image_data_uri
    try:
        import base64
        import io

        from PIL import Image

        img = Image.open(io.BytesIO(base64.b64decode(m.group(2))))
        img.load()
        buf = io.BytesIO()
        _flatten_alpha(img).save(buf, "PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception as exc:
        logger.debug("DMR vision transcode failed (%s) — sending as-is", type(exc).__name__)
        return image_data_uri


async def call_dmr_vision(
    image_data_uri: str,
    prompt: str,
    *,
    max_tokens: int = 60,
    temperature: float = 0.3,
    model_override: str | None = None,
) -> str | None:
    """Call DMR vision model (qwen3-vl) with an image and text prompt.

    Consolidates the duplicate _dmr_vision_query functions from
    image_enhance.py and media_ai.py into a single shared helper.

    Args:
        image_data_uri: Data URI (data:image/jpeg;base64,...) or raw base64 string
        prompt: Question or instruction about the image
        max_tokens: Max tokens to generate
        temperature: Sampling temperature
        model_override: Override the default vision model

    Returns:
        Text response, or None on failure (non-raising for graceful fallback)
    """
    from app.services.gpu_arbiter import await_media_idle

    await await_media_idle()
    model = _coerce_model_for_task(model_override, "vision", settings.DMR_VISION_MODEL)

    # Ensure it's a data URI
    if not image_data_uri.startswith("data:"):
        image_data_uri = f"data:image/jpeg;base64,{image_data_uri}"
    # Decode/encode is CPU-bound (multi-MB images) — keep it off the loop.
    image_data_uri = await asyncio.to_thread(_to_vision_safe_uri, image_data_uri)

    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": image_data_uri}},
                ],
            },
        ],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }

    # VRAM check — vision models are large. Unload idle runners, then give
    # DMR a moment to actually release the memory before posting.
    if not await _has_vram_for_model(model):
        logger.warning("DMR vision: insufficient VRAM")
        await _unload_idle_models()
        await asyncio.sleep(2.0)
        if not await _has_vram_for_model(model):
            await _wait_for_queue_drain(model, max_wait=20.0)

    await _ensure_model_configured(model)
    url = f"{settings.DMR_URL}/chat/completions"
    try:
        client = await _get_client()
        last_status: int | None = None
        from app.services.gpu_arbiter import dmr_slot

        # Slot held across both attempts — heal+retry stays atomic.
        async with _get_semaphore(), dmr_slot():
            for attempt in range(2):
                try:
                    resp = await client.post(url, json=payload, timeout=300.0)
                except (httpx.TimeoutException, httpx.TransportError):
                    # Cold-load timeout — the vision request queued behind other
                    # model loads on the shared GPU. TransportError covers a
                    # llama-server that died mid-request (RemoteProtocolError).
                    # Heal + retry once, same as the chat path's cold-start retry.
                    if attempt == 0:
                        logger.warning("DMR vision: timeout — healing GPU state and retrying")
                        if not _model_is_cpu_pinned(model):
                            await _free_gpu_memory()
                        await _ensure_model_configured(model, force=True)
                        continue
                    raise
                if resp.status_code == 200:
                    msg = resp.json()["choices"][0]["message"]
                    return _strip_think_tags(msg.get("content") or msg.get("reasoning_content") or "")
                last_status = resp.status_code
                if attempt == 0 and resp.status_code >= 500:
                    # Runner mid-(re)load or OOM while other models were queued —
                    # free VRAM, re-push config, retry once.
                    logger.warning("DMR vision: %s — healing GPU state and retrying", resp.status_code)
                    if not _model_is_cpu_pinned(model):
                        await _free_gpu_memory()
                    await _ensure_model_configured(model, force=True)
                    continue
                break
        logger.warning("DMR vision returned %s", last_status)
    except Exception as exc:
        logger.warning("DMR vision failed (%s)", type(exc).__name__)
    return None


# ── Request logging (improvement #14) ────────────────────────────────────────


async def get_dmr_requests(
    model: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Fetch recent DMR request/response records for debugging.

    Uses GET /engines/requests (verified live) — returns one entry per
    configured model (keyed by sha256 model ID) holding records[] with
    id/model/method/url/request/status_code/timestamp/user_agent/error.
    The docker-CLI path this replaced is unavailable inside the container.
    """
    try:
        client = await _get_client()
        resp = await client.get(f"{_dmr_base_url()}/engines/requests", timeout=10.0)
        if resp.status_code != 200:
            return []
        records: list[dict[str, Any]] = []
        for entry in resp.json():
            for rec in entry.get("records") or []:
                if model and model not in str(rec.get("model") or ""):
                    continue
                records.append(rec)
        records.sort(key=lambda r: int(r.get("timestamp") or 0), reverse=True)
        return records[:limit]
    except Exception as exc:
        logger.debug("DMR requests fetch failed (%s)", type(exc).__name__)
        return []


# ── JSON parsing helper ───────────────────────────────────────────────────────


def _parse_json_response(content: str) -> dict[str, Any]:
    """Parse JSON from a model response, handling markdown code blocks."""
    # Strip markdown code fences if present
    cleaned = content.strip()
    if cleaned.startswith("```"):
        # Remove first line (```json or ```) and last line (```)
        lines = cleaned.split("\n")
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        # Try to find JSON object in the text
        match = re.search(r"\{[\s\S]*\}", cleaned)
        if match:
            try:
                return json.loads(match.group())
            except json.JSONDecodeError:
                pass
        # Return raw content as text if we can't parse JSON
        return {"text": content, "_parse_error": True}


# ── Startup/shutdown hooks ───────────────────────────────────────────────────


async def on_startup() -> None:
    """Call on FastAPI startup to warm up DMR models."""
    # Run warmup in background so it doesn't block startup
    asyncio.create_task(warmup_models())


async def on_shutdown() -> None:
    """Call on FastAPI shutdown to clean up resources."""
    # Startup warmup may still be running in a background task — don't
    # leave the lock blocking the next start for the full TTL.
    await _release_warmup_lock()
    await close_client()
