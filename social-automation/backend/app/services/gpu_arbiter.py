"""GPU arbitration for the single 8GB card.

Owner directive (2026-10-04): only ONE model family may hold VRAM at a
time. Media jobs (ComfyUI image/video) must own the GPU exclusively —
the 2026-10-04 contention incident (ComfyUI + two DMR llama-servers
resident, 329MB free of 8GB) produced the distorted images that shipped
in that day's digest.

Design:
  - Media tasks wrap their ComfyUI call in ``media_gpu_lock()``, which
    takes a Redis lock (crash-safe via TTL), sets a fast busy flag, and
    unloads every resident DMR model through the HTTP API before the
    render starts. Released in ``finally``.
  - DMR entry points call ``await_media_idle()`` first: while the flag
    is set they poll-wait instead of loading a model into a full card.
    The wait is bounded — if a lock holder wedges, DMR degrades to
    competing rather than blocking forever.

The host-side manual equivalent is ``scripts/gpu_serial.py``.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import redis.asyncio as aioredis

from app.core.config import get_settings

logger = logging.getLogger(__name__)

_LOCK_KEY = "gpu:media_lock"
_BUSY_KEY = "gpu:media_busy"
# Safety TTL: a wedged holder self-releases. Long video jobs refresh it.
_LOCK_TTL_S = 1800
_LOCK_POLL_S = 2.0
# Busy-flag freshness: holders refresh every _HEARTBEAT_S; an orphaned
# flag (holder killed before finally) self-expires in _BUSY_TTL_S.
_BUSY_TTL_S = 90
_HEARTBEAT_S = 30
# How long a DMR caller waits for a media job to finish before competing
# anyway (keeps text inference bounded even if the flag leaks).
_DMR_WAIT_MAX_S = 300.0

# Cluster-wide single-flight FIFO for DMR requests.
_DMR_LOCK_KEY = "gpu:dmr_lock"
# Longest legitimate hold: the vision path allows 2×300s attempts plus
# heal inside the slot. A crashed holder self-releases at this TTL
# instead of deadlocking inference.
_DMR_LOCK_TTL_S = 660
# Bounded acquire — sized above one full chat retry cycle (~370s) so a
# queued caller waits out a legitimately long holder; a wedged holder
# still degrades callers to competing rather than blocking forever.
_DMR_LOCK_ACQUIRE_S = 480.0


async def _redis() -> aioredis.Redis:
    return aioredis.from_url(get_settings().REDIS_URL, decode_responses=True)


async def media_gpu_busy() -> bool:
    """True while a media job holds the GPU."""
    try:
        r = await _redis()
        try:
            return bool(await r.exists(_BUSY_KEY))
        finally:
            await r.aclose()
    except Exception:
        return False  # Redis down — can't arbitrate, proceed


async def await_media_idle(max_wait_s: float = _DMR_WAIT_MAX_S) -> None:
    """Block while a media job owns the GPU (bounded, best-effort)."""
    waited = 0.0
    while waited < max_wait_s and await media_gpu_busy():
        await asyncio.sleep(_LOCK_POLL_S)
        waited += _LOCK_POLL_S
    if waited:
        logger.info("[gpu-arbiter] waited %.0fs for media job to release GPU", waited)


@asynccontextmanager
async def media_gpu_lock(
    acquire_timeout_s: float = 600.0,
    *,
    ttl_s: int = _LOCK_TTL_S,
) -> AsyncIterator[None]:
    """Exclusive GPU access for one media job.

    Acquires the Redis lock, unloads resident DMR models, then yields.
    Non-holder DMR requests see ``media_gpu_busy()`` for the duration.
    If Redis is unreachable the lock degrades to a no-op with a warning —
    media generation must not depend on Redis being up.
    """
    token = uuid.uuid4().hex
    acquired = False
    r = None
    try:
        r = await _redis()
    except Exception as exc:
        logger.warning("[gpu-arbiter] Redis unreachable (%s) — running unserialized", type(exc).__name__)
        yield
        return

    try:
        waited = 0.0
        while waited < acquire_timeout_s:
            try:
                got = await r.set(_LOCK_KEY, token, nx=True, ex=ttl_s)
            except Exception as exc:
                # from_url is lazy — the first command is what actually
                # connects. Fail open the same way a refused constructor does.
                logger.warning(
                    "[gpu-arbiter] Redis unreachable (%s) — running unserialized",
                    type(exc).__name__,
                )
                yield
                return
            if got:
                acquired = True
                break
            await asyncio.sleep(_LOCK_POLL_S)
            waited += _LOCK_POLL_S
        if not acquired:
            raise TimeoutError(f"gpu media lock not acquired within {acquire_timeout_s:.0f}s")
        # Busy flag carries a short TTL refreshed by the heartbeat below —
        # a SIGKILLed/recreated holder skips the finally release, and a
        # stale busy flag starves every DMR caller behind a phantom render
        # (2026-11-29: 40min+ stale lock, ComfyUI idle). Dead holder → flag
        # dies in <=90s; live holder → heartbeat keeps it + the lock fresh
        # so long renders can't lose mutual exclusion at the 1800s TTL.
        await r.set(_BUSY_KEY, "1", ex=_BUSY_TTL_S)
        hb_stop = asyncio.Event()

        async def _heartbeat() -> None:
            while not hb_stop.is_set():
                try:
                    await asyncio.sleep(_HEARTBEAT_S)
                    if await r.get(_LOCK_KEY) == token:
                        # expire (not set) — never overwrite another holder.
                        await r.expire(_LOCK_KEY, ttl_s)
                        await r.set(_BUSY_KEY, "1", ex=_BUSY_TTL_S)
                    else:
                        return
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.debug("[gpu-arbiter] heartbeat failed", exc_info=True)

        hb = asyncio.create_task(_heartbeat())
        # Evict resident DMR models so the renderer sees a free card.
        # Imported here to avoid a module cycle (dmr imports this module
        # for the busy wait).
        from app.services.dmr import _unload_idle_models

        # Hold the DMR slot for the job's duration: an in-flight DMR
        # request drains first (bounded), and callers that slipped past
        # the busy check just before the flag was set queue behind the
        # render instead of racing a model load into a full card.
        async with dmr_slot(_for_media=True):
            await _unload_idle_models()
            logger.info("[gpu-arbiter] GPU lock acquired; DMR models unloaded")
            try:
                yield
            finally:
                # Return the card to DMR: ComfyUI caches loaded checkpoints
                # with no TTL, so without this the next llama-server load
                # hangs behind a full GPU until its client timeout (the
                # 2026-10-05 generate-content wedge).
                try:
                    import httpx

                    base = get_settings().COMFYUI_URL.rstrip("/")
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        q = await client.get(f"{base}/queue", timeout=3.0)
                        running = len((q.json() if q.status_code == 200 else {}).get("queue_running") or []) > 0
                        if not running:
                            await client.post(
                                f"{base}/free",
                                json={"unload_models": True, "free_memory": True},
                            )
                except Exception as exc:
                    logger.debug("[gpu-arbiter] post-job ComfyUI free failed (%s)", type(exc).__name__)
    finally:
        if acquired:
            hb_stop.set()
            hb.cancel()
        if r is not None:
            try:
                # Delete only if we still own the lock (TTL may have
                # expired and another job taken it).
                cur = await r.get(_LOCK_KEY)
                if acquired and cur == token:
                    await r.delete(_LOCK_KEY)
                await r.delete(_BUSY_KEY)
            finally:
                await r.aclose()


@asynccontextmanager
async def dmr_slot(
    *,
    _for_media: bool = False,
    max_acquire_s: float | None = None,
    fail_on_timeout: bool = False,
) -> AsyncIterator[None]:
    """Cluster-wide single-flight FIFO for DMR requests.

    The per-process asyncio.Semaphore (DMR_MAX_CONCURRENCY) cannot serialize
    across processes — 4 uvicorn workers + 3 celery workers each get their
    own, so N parallel requests still reach the runner. On a one-model 8GB
    card those requests become queued model loads that head-of-line block
    the scheduler until everything wedges (2026-10-05 incident: /api/ps
    responsive, inference deadlocked behind 5 queued loads).

    This Redis lock makes the runner see exactly one request at a time.
    FIFO-fair: pollers wake in rough arrival order. Chosen over LIFO —
    the n8n pipelines chain stages (embed → generate → rewrite → score),
    so LIFO would starve early stages behind later arrivals. Bounded
    acquire: a leaked/wedged holder degrades callers to competing rather
    than deadlocking inference. Redis down → no-op, never blocks callers.

    ``_for_media`` is used internally by ``media_gpu_lock``: it skips the
    media-busy re-check that would deadlock against the busy flag the
    media job itself just set.
    """
    token = uuid.uuid4().hex
    r = None
    acquired = False
    try:
        r = await _redis()
    except Exception as exc:
        logger.warning("[gpu-arbiter] Redis unreachable (%s) — DMR unserialized", type(exc).__name__)
        yield
        return
    try:
        acquire_s = _DMR_LOCK_ACQUIRE_S if max_acquire_s is None else max_acquire_s
        waited = 0.0
        while waited < acquire_s:
            try:
                got = await r.set(_DMR_LOCK_KEY, token, nx=True, ex=_DMR_LOCK_TTL_S)
            except Exception as exc:
                logger.warning(
                    "[gpu-arbiter] Redis unreachable (%s) — DMR unserialized",
                    type(exc).__name__,
                )
                yield
                return
            if got:
                acquired = True
                break
            await asyncio.sleep(1.0)
            waited += 1.0
        if not acquired:
            if fail_on_timeout:
                # Callers with a fast fallback (embeddings → CF BGE-M3) are
                # better served failing now than stalling then running
                # unserialized into a contended scheduler anyway.
                raise ConnectionError(f"DMR slot not acquired in {acquire_s:.0f}s — use cloud fallback")
            logger.warning(
                "[gpu-arbiter] DMR slot not acquired in %.0fs — proceeding unserialized",
                acquire_s,
            )
        if not _for_media:
            # Re-check: a caller that passed await_media_idle before the
            # busy flag was set (or acquired the slot after its TTL lapsed
            # mid-render) must not run inference into an active media job.
            # Bound by the caller's acquire budget so short-budget callers
            # (embeddings) can't stall 5min here after winning the slot.
            await await_media_idle(max_wait_s=min(acquire_s, _DMR_WAIT_MAX_S))
        try:
            yield
        finally:
            if acquired:
                # Delete only if we still own the slot (TTL may have
                # expired and another caller taken it).
                if await r.get(_DMR_LOCK_KEY) == token:
                    await r.delete(_DMR_LOCK_KEY)
    finally:
        if r is not None:
            await r.aclose()
