"""Local text-to-speech via Kokoro-82M ONNX — the narration voice of the
company video pipeline.

Why Kokoro: Apache-2.0 code AND weights, 82M params, CPU-viable (no GPU
contention with Wan2.2/FLUX renders), 8 languages. Chosen over Cloudflare
Aura-1 (paid per-character, eats the shared free-neuron pool the copy
pipeline needs) and over edge-tts (external dependency) — verified against
the 2026 TTS landscape research in the tiktok-content-ops skill.

Model files (~350MB) download once from the kokoro-onnx release assets into
``TTS_CACHE_DIR`` (default ``/app/pipeline-assets/tts`` — the bind-mounted
persistent artifacts dir) and are reused across tasks and restarts.

Availability degrades gracefully: when the onnxruntime/kokoro install, the
espeak-ng binary, or the model files are missing, ``available()`` is False
and callers fall back to the silent-video path instead of failing.
"""

from __future__ import annotations

import logging
import os
import shutil
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)

TTS_CACHE_DIR = os.environ.get("TTS_CACHE_DIR", "/app/pipeline-assets/tts")
TTS_VOICE = os.environ.get("TTS_VOICE", "af_heart")
TTS_SPEED = float(os.environ.get("TTS_SPEED", "1.05"))

# fp16 re-export from the model-files-v1.1 release: half the RAM of fp32 on
# this memory-pressed host (spectral correlation 0.999 vs fp32) AND the
# duration output create_timed() needs for word-level captions. The original
# v1.0 export lacks it — timestamps silently degrade without these files.
_MODEL_FILES = {
    "kokoro-v1.0.fp16.onnx": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/kokoro-v1.0.fp16.onnx",
    "voices-v1.0.bin": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/voices-v1.0.bin",
}
_SAMPLE_RATE = 24000  # kokoro output rate
TTS_INIT_RETRY_S = float(os.environ.get("TTS_INIT_RETRY_S", "300"))

_kokoro = None
_kokoro_failed = False


def _cache() -> Path:
    return Path(TTS_CACHE_DIR)


def models_present() -> bool:
    c = _cache()
    return all((c / name).exists() and (c / name).stat().st_size > 1_000_000 for name in _MODEL_FILES)


def ensure_models() -> bool:
    """Download the model files once. Returns True when both are usable."""
    if models_present():
        return True
    try:
        c = _cache()
        c.mkdir(parents=True, exist_ok=True)
        for name, url in _MODEL_FILES.items():
            dest = c / name
            tmp = c / f"{name}.part"
            logger.info("[tts] downloading %s …", name)
            urllib.request.urlretrieve(url, tmp)  # noqa: S310 — pinned upstream release asset
            tmp.rename(dest)
            logger.info("[tts] %s ready (%.0f MB)", name, dest.stat().st_size / 1e6)
        return models_present()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[tts] model download failed: %s", str(exc)[:160])
        return False


def _espeak_ok() -> bool:
    if shutil.which("espeak-ng") or shutil.which("espeak"):
        return True
    try:
        import espeakng_loader  # noqa: F401

        return True
    except ImportError:
        return False


def available() -> bool:
    """True when narration synthesis can run locally right now."""
    if not _espeak_ok():
        return False
    try:
        import kokoro_onnx  # noqa: F401
        import onnxruntime  # noqa: F401
    except ImportError:
        return False
    return models_present() or ensure_models()


def _get_kokoro():
    """Lazy singleton — the onnx session load is expensive."""
    global _kokoro, _kokoro_failed
    if _kokoro is not None:
        return _kokoro
    try:
        from kokoro_onnx import Kokoro

        c = _cache()
        _kokoro = Kokoro(str(c / "kokoro-v1.0.fp16.onnx"), str(c / "voices-v1.0.bin"))
        return _kokoro
    except Exception as exc:  # noqa: BLE001
        # No permanent latch: init failures are fast (unlike successful session
        # loads) and almost always transient — model files mid-download, host
        # RAM pressure while a big LLM loads. Latching forever turned one bad
        # moment into a silent worker for its whole lifetime (verified live
        # 2026-12-03: celery-path videos lost narration after a first-attempt
        # failure). Throttle retries instead: at most one init attempt per
        # TTS_INIT_RETRY_S seconds.
        import time as _t

        now = _t.monotonic()
        if now - float(getattr(_get_kokoro, "_last_fail", 0.0)) < TTS_INIT_RETRY_S:
            return None
        _get_kokoro._last_fail = now
        logger.warning("[tts] kokoro init failed: %s", str(exc)[:160])
        return None


def synthesize_to_file(text: str, out_path: Path, *, voice: str | None = None, speed: float | None = None) -> float | None:
    """Synthesize ``text`` to a wav file; returns duration in seconds.

    None on any failure — callers treat TTS as an enhancement layer, never
    a hard dependency of the render.
    """
    text = (text or "").strip()
    if not text:
        return None
    ko = _get_kokoro()
    if ko is None:
        return None
    try:
        import wave

        import numpy as np

        samples, rate = ko.create(text, voice=voice or TTS_VOICE, speed=speed or TTS_SPEED, lang="en-us")
        if samples is None or len(samples) == 0:
            return None
        # stdlib wave writer — float32 [-1,1] → 16-bit PCM. No soundfile/
        # libsndfile dependency in the image for one wav writer.
        pcm16 = (np.clip(samples, -1.0, 1.0) * 32767).astype(np.int16)
        with wave.open(str(out_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm16.tobytes())
        return len(pcm16) / float(rate)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[tts] synthesis failed (%s): %s", type(exc).__name__, str(exc)[:160])
        return None


def synthesize_timed(text: str, out_path: Path, *, voice: str | None = None, speed: float | None = None) -> tuple[float, list[dict]] | None:
    """Like synthesize_to_file but also returns word-level timestamps.

    Uses kokoro-onnx 0.6.x create_timed() (needs the v1.1 re-exported model —
    see _MODEL_FILES). Return shape: (duration_seconds, [{word, start, end}])
    with times relative to the narration start. None on any failure — the
    caller degrades to uncaptioned video.
    """
    text = (text or "").strip()
    if not text:
        return None
    ko = _get_kokoro()
    if ko is None:
        return None
    try:
        import wave

        import numpy as np

        samples, rate, timings = ko.create_timed(text, voice=voice or TTS_VOICE, speed=speed or TTS_SPEED, lang="en-us")
        if samples is None or len(samples) == 0:
            return None
        pcm16 = (np.clip(samples, -1.0, 1.0) * 32767).astype(np.int16)
        with wave.open(str(out_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm16.tobytes())
        # create_timed yields PHONEME-level timings (start/end/phoneme), not
        # words. Reconstruct word timing by distributing each whitespace-
        # separated word across the exact phoneme span proportional to its
        # character length — within a 4-word caption group the deviation is
        # imperceptible, and the span itself (speech start/end) is exact.
        words = []
        tokens = text.split()
        if tokens and timings:
            span_start = float(timings[0].start)
            span_end = float(timings[-1].end)
            total_chars = sum(max(1, len(t)) for t in tokens)
            cursor = span_start
            span = max(0.01, span_end - span_start)
            for tok in tokens:
                share = span * (max(1, len(tok)) / total_chars)
                words.append({"word": tok, "start": round(cursor, 3), "end": round(cursor + share, 3)})
                cursor += share
        return len(pcm16) / float(rate), words
    except Exception as exc:  # noqa: BLE001
        logger.warning("[tts] timed synthesis failed (%s): %s", type(exc).__name__, str(exc)[:160])
        return None
